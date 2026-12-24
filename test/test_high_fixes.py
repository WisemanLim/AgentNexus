"""보안 검토 High 결함 회귀 — 첫 실행 관리자 단계 · 권한 부여 상한 · 외부 인가 서버 토큰 교환."""
import anyio
import httpx
import jwt
import pytest

from app.core import security
from app.core.auth import authenticate_token
from app.core.errors import ApiError
from app.core.http import register_mount
from app.db import SessionLocal
from app.models import McpServer, Setting, SettingHistory, User
from app.services import mcp_gateway, totp
from test.test_setup import PW, fresh  # noqa: F401

RBAC = "/api/v1/identity/rbac"


def _identity_body(username: str) -> dict:
    secret = totp.new_secret()
    return {"admin": {"username": username, "email": "x@agentnexus.local", "password": PW},
            "mfa": {"secret": secret, "code": totp.code_at(secret)}}


def _admin_hash() -> str:
    with SessionLocal() as db:
        return db.query(User).filter(User.username == "admin").one().password_hash


def test_identity_step_closed_after_setup(client, H):
    with SessionLocal() as db:
        row = db.get(Setting, "setup.completed")
        saved = row.value if row else None
        db.merge(Setting(key="setup.completed", value=True))
        db.commit()
    before = _admin_hash()
    try:
        for who in ("operator", "admin"):
            for name in ("admin", "e-high-new"):
                res = client.post("/api/v1/setup/identity", json=_identity_body(name), headers=H[who])
                assert res.status_code == 403 and res.json()["code"] == "setup_completed", (who, name, res.text)
    finally:
        with SessionLocal() as db:
            db.merge(Setting(key="setup.completed", value=saved))
            db.commit()
    assert _admin_hash() == before


def test_identity_step_needs_admin_role_during_setup(client, H, fresh):  # noqa: F811
    before = _admin_hash()
    res = client.post("/api/v1/setup/identity", json=_identity_body("admin"), headers=H["operator"])
    assert res.status_code == 403 and res.json()["code"] == "admin_grant_forbidden"
    code = client.post("/api/v1/setup/code", headers=H["operator"])  # 설정 코드로 돌아가는 길도 막는다
    assert code.status_code == 403 and code.json()["code"] == "admin_grant_forbidden"
    assert client.get("/api/v1/setup/progress", headers=H["operator"]).status_code == 200  # 다른 단계는 그대로
    with SessionLocal() as db:
        if db.query(User).filter(User.username == "e-high-admin2").first() is None:
            db.add(User(id="usr_e_high2", sub="usr_e_high2", issuer=security.issuer(), username="e-high-admin2", roles=["admin"]))
            db.commit()
    try:
        other = client.post("/api/v1/setup/identity", json=_identity_body("e-high-admin2"), headers=H["admin"])
        assert other.status_code == 409  # 다른 관리자 계정 재설정 금지
    finally:
        with SessionLocal() as db:
            db.delete(db.get(User, "usr_e_high2"))
            db.commit()
    assert _admin_hash() == before


def test_rbac_grant_ceiling(client, H):
    def put(ov, who="security"):
        return client.put(RBAC, json={"overrides": ov, "reason": "상한 시험"}, headers=H[who])
    try:
        assert put({"security": {"add": ["admin:write"]}}).json()["code"] == "admin_grant_forbidden"
        assert put({"operator": {"remove": ["admin:write"]}}).json()["code"] == "admin_grant_forbidden"
        assert put({"user": {"add": ["admin:write"]}}).json()["code"] == "admin_grant_forbidden"
        assert put({"security": {"add": ["cost:read"]}}).json()["code"] == "grant_exceeds_own"  # 자기 역할에 없는 권한
        assert put({"user": {"add": ["cost:read"]}}).status_code == 200  # 다른 역할의 일반 권한은 보안 담당 업무
        assert put({"security": {"remove": ["policy:write"]}}, "admin").status_code == 200
        assert put({}).json()["code"] == "grant_exceeds_own"  # admin 이 회수한 권한을 스스로 되살리지 못한다
        assert put({"security": {"remove": ["policy:write"]}, "user": {"add": ["cost:read"]}}).status_code == 200
    finally:
        assert put({}, "admin").status_code == 200


def test_rbac_revert_respects_ceiling(client, H):
    try:
        client.put(RBAC, json={"overrides": {"user": {"add": ["admin:write"]}}, "reason": "x"}, headers=H["admin"])
        client.put(RBAC, json={"overrides": {}, "reason": "x"}, headers=H["admin"])
        with SessionLocal() as db:
            hid = next(h.id for h in db.query(SettingHistory).filter(SettingHistory.key == "rbac.overrides")
                       .order_by(SettingHistory.ts.desc()) if "admin:write" in str(h.value))
        res = client.post("/api/v1/admin/settings/revert", json={"history_id": hid}, headers=H["operator"])
        assert res.status_code == 403 and res.json()["code"] == "admin_grant_forbidden"
    finally:
        client.put(RBAC, json={"overrides": {}, "reason": "원복"}, headers=H["admin"])


def test_self_role_change_cannot_escalate(client, H):
    with SessionLocal() as db:
        uid = db.query(User).filter(User.username == "security").one().id
    url = f"/api/v1/identity/users/{uid}"
    res = client.patch(url, json={"roles": ["security", "operator"]}, headers=H["security"])
    assert res.status_code == 403 and res.json()["code"] == "admin_grant_forbidden"
    assert client.patch(url, json={"roles": ["security"]}, headers=H["security"]).status_code == 200


def test_external_as_never_receives_platform_token(client, tokens):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(httpx.QueryParams(request.content.decode())))
        return httpx.Response(200, json={"access_token": "ext-token", "expires_in": 60})

    register_mount("https://as.ehigh.example", async_transport=httpx.MockTransport(handler))
    with SessionLocal() as db:
        srv = McpServer(id="ehigh", name="ehigh", transport="streamable-http", endpoint="https://ehigh.example/mcp", server_json={},
                        owner="ehigh", auth={"type": "oauth2", "authorization_server": "https://as.ehigh.example",
                                             "token_endpoint": "https://as.ehigh.example/token", "scopes_supported": ["read"]})
        db.add(srv)
        mcp_gateway.ensure_exchange_policy(db, srv)
        db.commit()
        ref, p = mcp_gateway.ServerRef.of(srv), authenticate_token(db, tokens["user"])
    try:
        assert anyio.run(mcp_gateway.upstream_token, ref, p, None) == {"Authorization": "Bearer ext-token"}
        sent = seen["subject_token"]
        claims = jwt.decode(sent, options={"verify_signature": False})
        assert sent != tokens["user"] and claims["aud"] == "mcp:ehigh" and claims["sub"] == p.sub
        assert claims["exp"] - claims["iat"] <= 300
        with SessionLocal() as db, pytest.raises(ApiError):
            authenticate_token(db, sent)  # 받은 쪽이 플랫폼 API 에 다시 쓸 수 없다
        assert client.get("/api/v1/me", headers={"Authorization": f"Bearer {sent}"}).status_code == 401
    finally:
        with SessionLocal() as db:
            db.delete(db.get(McpServer, "ehigh"))
            db.commit()
