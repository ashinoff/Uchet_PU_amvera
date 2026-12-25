"""Единый вход через платформу (Keycloak) — проверка access-токена.

Проверяем JWT платформы по публичным ключам Keycloak (JWKS): подпись, iss,
exp и azp. У public-клиента `web-desktop` в access-токене aud обычно
"account", поэтому aud НЕ требуем — вместо этого проверяем azp.
JWKS кэшируется в процессе и перечитывается при неизвестном kid или после
TTL — Keycloak не дёргается на каждый запрос. Сам токен никогда не
логируется и не сохраняется — только причины отказа.

Библиотека: python-jose (уже используется в main.py) — новых зависимостей нет.

Переменные окружения (значения по умолчанию — боевые адреса платформы):
  PLATFORM_SSO       — true/false, фиче-флаг (по умолчанию false)
  KEYCLOAK_URL       — https://keycloak-waw-ashinoff.waw0.amvera.dev
  KEYCLOAK_REALM     — platform
  KEYCLOAK_AZP       — web-desktop
  PLATFORM_ORIGIN    — https://sue-system-2-ashinoff.waw0.amvera.dev
  SVET_ACCESS_ROLE   — realm-роль, без которой не пускать (пусто — пускать всех; было svet-user)
"""
import os
import json
import time
import urllib.request
from typing import Optional

from jose import JWTError, jwt

PLATFORM_SSO = os.getenv("PLATFORM_SSO", "false").lower() in ("1", "true", "yes")
KEYCLOAK_URL = os.getenv("KEYCLOAK_URL", "https://keycloak-waw-ashinoff.waw0.amvera.dev").rstrip("/")
KEYCLOAK_REALM = os.getenv("KEYCLOAK_REALM", "platform")
KEYCLOAK_AZP = os.getenv("KEYCLOAK_AZP", "web-desktop")
PLATFORM_ORIGIN = os.getenv("PLATFORM_ORIGIN", "https://sue-system-2-ashinoff.waw0.amvera.dev")
# Пусто (по умолчанию) — пускаем всех вошедших в платформу: роль в «Светлячке»
# определяется по email из своей базы (решение владельца 24.11.2026).
SVET_ACCESS_ROLE = os.getenv("SVET_ACCESS_ROLE", "").strip()

KEYCLOAK_ISSUER = f"{KEYCLOAK_URL}/realms/{KEYCLOAK_REALM}"
# Keycloak пишет в iss свой основной адрес. После блокировки amvera.tech (24.12.2026)
# ходим в него по .amvera.dev, а в токенах пока остаётся старый — принимаем оба.
KEYCLOAK_ISSUERS = {KEYCLOAK_ISSUER, f"https://keycloak-waw-ashinoff.waw0.amvera.tech/realms/{KEYCLOAK_REALM}"}
KEYCLOAK_JWKS_URL = f"{KEYCLOAK_ISSUER}/protocol/openid-connect/certs"

_JWKS_TTL_SECONDS = 3600
# После неудачной попытки не ходим в Keycloak столько секунд — иначе каждый
# запрос ждёт таймаут 5 с, пока сеть до waw0 лежит.
_JWKS_RETRY_SECONDS = 300
# Запасная копия публичных ключей realm (снята с JWKS_URL). Публичные — не
# секрет. Используется, когда Keycloak недоступен из региона (сбой 24.12.2026:
# msk1 не видел waw0, вход падал с 401). При ротации ключей — обновить файл.
_JWKS_FALLBACK_FILE = os.path.join(os.path.dirname(__file__), "keycloak_jwks.json")
_jwks_cache: dict = {"keys": None, "fetched_at": 0.0, "failed_at": 0.0}


def _load_fallback_jwks() -> Optional[dict]:
    try:
        with open(_JWKS_FALLBACK_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


class TokenError(Exception):
    """Токен не прошёл проверку. Сообщение безопасно логировать (без токена)."""


def _fetch_jwks() -> dict:
    req = urllib.request.Request(KEYCLOAK_JWKS_URL, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _get_jwks(force: bool = False) -> dict:
    now = time.time()
    stale = (now - _jwks_cache["fetched_at"]) > _JWKS_TTL_SECONDS
    recently_failed = (now - _jwks_cache["failed_at"]) < _JWKS_RETRY_SECONDS
    if (force or _jwks_cache["keys"] is None or stale) and not recently_failed:
        try:
            _jwks_cache["keys"] = _fetch_jwks()
            _jwks_cache["fetched_at"] = now
            _jwks_cache["failed_at"] = 0.0
        except Exception as exc:
            _jwks_cache["failed_at"] = now
            # Keycloak недоступен — работаем на последних ключах или запасной копии.
            print(f"⚠️ JWKS недоступен по {KEYCLOAK_JWKS_URL} ({exc.__class__.__name__}) — использую сохранённые ключи")
    if _jwks_cache["keys"] is None:
        _jwks_cache["keys"] = _load_fallback_jwks()
    if _jwks_cache["keys"] is None:
        raise TokenError(f"JWKS недоступен по {KEYCLOAK_JWKS_URL}, запасной копии нет")
    return _jwks_cache["keys"]


def _find_key(kid: str, jwks: dict) -> Optional[dict]:
    for key in jwks.get("keys", []):
        if key.get("kid") == kid:
            return key
    return None


def verify_token(token: str) -> dict:
    """Вернуть проверенные claims или бросить TokenError с безопасной причиной."""
    try:
        header = jwt.get_unverified_header(token)
    except JWTError as exc:
        raise TokenError(f"повреждённый заголовок токена ({exc.__class__.__name__})")

    kid = header.get("kid")
    if not kid:
        raise TokenError("в заголовке токена нет kid")

    key = _find_key(kid, _get_jwks())
    if key is None:
        # Ключи могли ротироваться — один раз перечитываем JWKS.
        key = _find_key(kid, _get_jwks(force=True))
    if key is None:
        raise TokenError("ключ подписи не найден в JWKS")

    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=[header.get("alg", "RS256")],
            options={"verify_aud": False, "verify_iss": False},  # public-клиент: aud обычно "account"
        )
    except JWTError as exc:
        # Покрывает плохую подпись / просрочен / не тот issuer.
        raise TokenError(f"невалидный токен ({exc.__class__.__name__})")

    if claims.get("iss") not in KEYCLOAK_ISSUERS:
        raise TokenError(f"неожиданный issuer: {claims.get('iss')!r}")

    azp = claims.get("azp")
    if azp != KEYCLOAK_AZP:
        raise TokenError(f"неожиданный azp: {azp!r}")

    return claims


def identity_from_claims(claims: dict) -> dict:
    """Личность пользователя платформы из проверенных claims."""
    return {
        "keycloak_id": claims.get("sub"),
        "username": claims.get("preferred_username"),
        "email": claims.get("email"),
        "full_name": claims.get("name"),
        "roles": (claims.get("realm_access") or {}).get("roles", []),
    }


def has_svet_access(roles) -> bool:
    """True, если роль доступа не задана или она есть в токене."""
    return not SVET_ACCESS_ROLE or SVET_ACCESS_ROLE in roles
