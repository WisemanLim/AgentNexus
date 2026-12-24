"""시크릿 저장소 (FR-G02, SCR-H06) — Fernet 암호화. 평문은 저장·로그·API 응답에 남기지 않는다."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import keys
from app.core.errors import forbidden, not_found
from app.core.ids import new_id
from app.db import utcnow
from app.models import Secret


# ── 시크릿 참조 인가 — 대상 설정(auth)이 가리키는 시크릿 이름. 자기 네임스페이스(예: mcp/{id}/) 밖의 시크릿(공급자 키 등)을
# 가리키게 하면 엔드포인트를 바꿔 그 값을 외부로 보낼 수 있으므로, 시크릿 관리 권한(gateway:write)이 있어야 한다.
SECRET_MANAGE = "gateway:write"


def foreign_refs(auth: dict | None, own_prefix: str) -> list[str]:
    auth = auth or {}
    tls = auth.get("tls") if isinstance(auth.get("tls"), dict) else {}
    return [str(r) for r in (auth.get("secret_ref"), tls.get("ca_secret"), tls.get("client_cert_secret"))
            if r and not str(r).startswith(own_prefix)]


def check_refs(p, auth: dict | None, own_prefix: str) -> None:
    refs = foreign_refs(auth, own_prefix)
    if refs and not p.has(SECRET_MANAGE):
        raise forbidden(f"다른 대상의 시크릿은 시크릿 관리 권한({SECRET_MANAGE})이 있어야 참조할 수 있습니다.",
                        code="secret_ref_forbidden", refs=refs)


DESTINATION_KEYS = ("token_endpoint", "authorization_server", "resource_metadata", "token_url", "mode", "secret_ref",
                    "type", "scheme", "header", "tls")
# mode: 서비스 → 위임 교환이면 사용자 토큰이 간다 · secret_ref: 떼었다가(엔드포인트 변경) 다시 붙이는 두 단계 우회 차단 ·
# type·scheme·header·tls: 시크릿을 어떤 형태로(교환 → 그대로 헤더) 어디에(검증 끈 TLS) 보내는지 — 묶인 시크릿이 있으면 같은 규칙


def destination_changed(old: dict | None, new: dict | None) -> bool:
    """인증 설정 중 자격 증명이 가는 곳(인가 서버·토큰 엔드포인트·메타데이터)이 바뀌는가 — 엔드포인트 변경과 같은 취급 (D19-④)."""
    old, new = old or {}, new or {}
    return any(k in new and new[k] != old.get(k) for k in DESTINATION_KEYS)


def check_destination(p, auth: dict | None, changed: bool, new_secret: bool) -> None:
    """자격 증명이 묶인 대상의 전송처(엔드포인트·token_url·인가 서버)를 바꾸면 저장된 값이 새 주소로 간다 — 새 값을 함께 넣지 않으면
    시크릿 관리 권한이 필요하다. 외부 인가 서버로의 토큰 교환은 사용자 플랫폼 토큰이 가므로 새 시크릿과 무관하게 필요하다 (D19-④)."""
    from app.core.security import issuer
    auth = auth or {}
    tls = auth.get("tls") if isinstance(auth.get("tls"), dict) else {}
    external_obo = (auth.get("type") == "oauth2" and auth.get("mode", "exchange") != "service"
                    and (auth.get("authorization_server") or "").rstrip("/") not in ("", issuer()))
    bound = (auth.get("secret_ref") or tls.get("client_cert_secret")) and not new_secret
    if changed and (bound or external_obo) and not p.has(SECRET_MANAGE):
        raise forbidden(f"자격 증명이 연결된 대상의 전송처 변경은 시크릿 관리 권한({SECRET_MANAGE})이 필요합니다 — "
                        "새 자격 증명을 함께 넣거나 운영자에게 요청하세요.", code="secret_destination_forbidden")


def put(db: Session, name: str, value: str, kind: str = "api_key", description: str | None = None) -> Secret:
    row = db.scalars(select(Secret).where(Secret.name == name)).first()
    cipher = keys.fernet().encrypt(value.encode()).decode()
    if row is None:
        row = Secret(id=new_id("sec"), name=name, kind=kind, ciphertext=cipher, last4=value[-4:] if len(value) >= 8 else None,
                     description=description)
        db.add(row)
    else:
        row.ciphertext = cipher
        row.last4 = value[-4:] if len(value) >= 8 else None
        row.rotated_at = utcnow()
        if description is not None:
            row.description = description
    db.flush()
    return row


def get_plain(db: Session, name: str | None) -> str | None:
    if not name:
        return None
    row = db.scalars(select(Secret).where(Secret.name == name)).first()
    if row is None:
        return None
    return keys.fernet().decrypt(row.ciphertext.encode()).decode()


def require_plain(db: Session, name: str) -> str:
    value = get_plain(db, name)
    if value is None:
        raise not_found(f"secret {name}")
    return value


def masked(row: Secret) -> dict:
    return {"id": row.id, "name": row.name, "kind": row.kind, "masked": f"••••{row.last4}" if row.last4 else "••••",
            "description": row.description, "created_at": row.created_at, "rotated_at": row.rotated_at,
            "expires_at": row.expires_at}
