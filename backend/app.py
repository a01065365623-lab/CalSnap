"""Gemini 프록시 백엔드.

CalSnap Flutter 앱(GeminiFoodRecognitionService)이 사진 기반/텍스트 기반 음식 인식을
위해 호출하는 서버. Gemini API 키를 서버에만 보관해 클라이언트 바이너리에 키가
노출되지 않도록 한다.

PROXY_API_KEY는 앱 바이너리에 들어 있어 추출이 가능하므로 "앱 밖 호출 차단" 수단이
아니다. 비용 남용은 아래 여러 겹의 한도로 막는다(바깥쪽부터):
  1. 요청 본문 크기 상한(MAX_CONTENT_LENGTH, 본문을 읽기 전에 413)
  2. IP당 분당 요청 수(IP_RATE_LIMIT_PER_MINUTE, 캐시 히트 포함)
  3. 기기(X-User-Id)당 하루 횟수(DAILY_LIMIT_*)
  4. IP당 하루 횟수(IP_DAILY_LIMIT_*) — X-User-Id를 바꿔 가며 우회하는 것을 막는다
  5. 서버 전체 하루 총량(GLOBAL_DAILY_LIMIT_*) — 최종 비용 상한
카운터 저장소 장애 시에는 통과시키지 않고 503으로 거절한다(fail-closed).

환경변수
  GEMINI_API_KEY : Google AI Studio(https://aistudio.google.com/apikey)에서 발급받은
                    Gemini API 키.
  GEMINI_MODEL   : 사용할 Gemini 모델 ID(기본 gemini-3.8-flash). 'gemini-flash-latest' 같은
                    별칭은 새 모델이 나오면 예고 없이 바뀌어 응답 형식·품질이 흔들릴 수 있어서,
                    기본값은 정식(stable) 버전명으로 고정한다.
  GEMINI_TIMEOUT_SECONDS : Gemini 호출 1회 타임아웃(기본 25초, 자동 재시도 없음). 앱 타임아웃
                    (35초)·gunicorn --timeout(45초)보다 짧아야 사용자에게 정상 오류가 간다.
  PROXY_API_KEY  : 클라이언트가 X-API-Key 헤더로 보내야 하는 공유 시크릿. **필수** —
                    미설정이면 /health 외 모든 경로가 503으로 거절된다(fail-closed).
  DATABASE_URL   : 일일 사용 횟수 카운터를 저장할 PostgreSQL 접속 URL(Railway Postgres
                    플러그인을 붙이면 자동 주입). 미설정/기동 시 접속 실패면 메모리 카운터로
                    대체되며, 그 경우 서버 재시작 시 카운트가 초기화된다.
  DAILY_LIMIT_PHOTO : 기기(X-User-Id)당 하루 사진 인식(/recognize) 허용 횟수(기본 3).
  DAILY_LIMIT_TEXT  : 기기당 하루 직접 입력 추정(/recognize-text) 허용 횟수(기본 20).
  DAILY_LIMIT_PHOTO_PREMIUM : 구독자용 하루 사진 인식 횟수(기본 30). 구독 기능 연결 전이라
                    아직 사용하지 않는다.
  IP_DAILY_LIMIT_PHOTO / IP_DAILY_LIMIT_TEXT : IP당 하루 허용 횟수(기본 30 / 150). 통신사
                    NAT로 여러 기기가 IP 하나를 같이 쓸 수 있어 기기 한도의 10배 안팎으로 둔다.
                    서버 메모리에만 두며(DB에 저장 안 함) 날짜가 바뀌거나 재시작하면 초기화된다.
  IP_RATE_LIMIT_PER_MINUTE : IP당 분당 인식 요청 수(기본 10, 캐시 히트 포함).
  GLOBAL_DAILY_LIMIT_PHOTO / GLOBAL_DAILY_LIMIT_TEXT : 서버 전체 하루 Gemini 호출 상한
                    (기본 1000 / 5000). Gemini 오류로 끝난 호출도 과금됐을 수 있어 되돌리지 않는다.
  TRUSTED_PROXY_COUNT : 앞단 리버스 프록시 수(기본 1 = Railway 엣지). X-Forwarded-For의
                    오른쪽에서 이 개수번째 값을 클라이언트 IP로 본다. 0이면 헤더를 무시한다.
  IMAGE_MAX_BYTES : 디코딩된 이미지 최대 바이트(기본 4MB). 현재 앱은 768px JPEG(수백 KB 이하)를
                    보내지만, 0.1.4 이전 앱은 디코딩 못 한 HEIC 원본을 그대로 올려서 여유를 둔다.
  IMAGE_MAX_DIMENSION : Gemini로 보낼 긴 변 최대 px(기본 768, 앱 업로드 규격과 동일). 더 큰
                    이미지(구버전 앱의 1024px 등)는 거절하지 않고 서버에서 줄여서 보낸다.
  IMAGE_MAX_PIXELS : 받아들일 원본 최대 픽셀 수(기본 4천만, 압축 폭탄 방지).
  CACHE_MAX_ENTRIES : 동일 요청 응답 캐시 최대 항목 수(기본 5000).
  한도는 0 이하로 설정하면 제한하지 않는다. 날짜 경계는 한국시간(KST) 자정.
"""
import base64
import binascii
import collections
import datetime
import hashlib
import hmac
import io
import json
import logging
import math
import os
import threading
import time

import google.generativeai as genai
from google.api_core.exceptions import DeadlineExceeded, GoogleAPICallError, ResourceExhausted
from flask import Flask, jsonify, request
from PIL import Image, ImageOps
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.middleware.proxy_fix import ProxyFix

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("calsnap-proxy")


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("환경변수 %s 값이 정수가 아니어서 기본값 %d을 씁니다.", name, default)
        return default


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("환경변수 %s 값이 숫자가 아니어서 기본값 %s을 씁니다.", name, default)
        return default


_PROXY_API_KEY = os.environ.get("PROXY_API_KEY") or ""
if not _PROXY_API_KEY.strip():
    _PROXY_API_KEY = ""
    logger.critical("PROXY_API_KEY 미설정 — /health 외 모든 요청을 503으로 거절합니다.")

_DAILY_LIMITS = {
    "photo": _env_int("DAILY_LIMIT_PHOTO", 3),
    "text": _env_int("DAILY_LIMIT_TEXT", 20),
}
# 구독자용 사진 한도. 구독 기능을 붙일 때 구독 여부에 따라 _DAILY_LIMITS["photo"] 대신 쓴다.
_DAILY_LIMIT_PHOTO_PREMIUM = _env_int("DAILY_LIMIT_PHOTO_PREMIUM", 30)
_IP_DAILY_LIMITS = {
    "photo": _env_int("IP_DAILY_LIMIT_PHOTO", 30),
    "text": _env_int("IP_DAILY_LIMIT_TEXT", 150),
}
_GLOBAL_DAILY_LIMITS = {
    "photo": _env_int("GLOBAL_DAILY_LIMIT_PHOTO", 1000),
    "text": _env_int("GLOBAL_DAILY_LIMIT_TEXT", 5000),
}
_IP_RATE_LIMIT_PER_MINUTE = _env_int("IP_RATE_LIMIT_PER_MINUTE", 10)
_TRUSTED_PROXY_COUNT = max(_env_int("TRUSTED_PROXY_COUNT", 1), 0)
_GEMINI_TIMEOUT_SECONDS = _env_float("GEMINI_TIMEOUT_SECONDS", 25.0)
_IMAGE_MAX_BYTES = _env_int("IMAGE_MAX_BYTES", 4 * 1024 * 1024)
_IMAGE_MAX_DIMENSION = _env_int("IMAGE_MAX_DIMENSION", 768)
_IMAGE_MAX_PIXELS = _env_int("IMAGE_MAX_PIXELS", 40_000_000)
_CACHE_MAX_ENTRIES = _env_int("CACHE_MAX_ENTRIES", 5000)
# /recognize-text 본문은 음식명(100자)+숫자 몇 개라 이 정도면 충분하다.
_MAX_TEXT_BODY_BYTES = 16 * 1024
_KST = datetime.timezone(datetime.timedelta(hours=9))
# daily_usage 행(기기 ID 해시 + 날짜별 횟수) 보관 일수. 개인정보처리방침의 "7일"과 맞춰야 한다.
_USAGE_RETENTION_DAYS = 7
_GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "").strip() or "gemini-3.8-flash"
# daily_usage 테이블에서 서버 전체 총량을 세는 행의 client_key. 실제 키는 16자리 hex 해시라
# 겹치지 않는다.
_GLOBAL_CLIENT_KEY = "__global__"

app = Flask(__name__)
# base64는 원본의 4/3배 + JSON 필드(hint, language) 여유분. 이보다 큰 본문은 읽기 전에 413.
app.config["MAX_CONTENT_LENGTH"] = (math.ceil(_IMAGE_MAX_BYTES / 3) * 4 + 64 * 1024) if _IMAGE_MAX_BYTES > 0 else None
if _TRUSTED_PROXY_COUNT > 0:
    # 신뢰할 프록시 수만큼만 X-Forwarded-For를 오른쪽에서 읽어 request.remote_addr에 반영한다.
    # 클라이언트가 직접 써 넣은 왼쪽 값은 무시되므로 IP를 위조해 한도를 피할 수 없다.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=_TRUSTED_PROXY_COUNT, x_proto=0, x_host=0, x_port=0, x_prefix=0)

Image.MAX_IMAGE_PIXELS = _IMAGE_MAX_PIXELS if _IMAGE_MAX_PIXELS > 0 else None

_PROMPT = (
    "이 사진 속 음식의 정확한 이름, 100g당 예상 칼로리(kcal), 추정 총 중량(g), "
    "100g당 예상 탄수화물(g)/단백질(g)/지방(g)을 JSON으로만 답해줘: "
    "{foodName, caloriesPer100g, estimatedWeightG, carbsG, proteinG, fatG}. "
    "사진에 여러 음식이 있으면 각각의 이름·칼로리·중량·탄단지를 모두 파악해서 "
    "칼로리·중량·탄수화물·단백질·지방을 각각 합산한 뒤, 대표 이름(예: '목살 스테이크 정식')과 "
    "합산 칼로리(caloriesPer100g), 합산 중량(estimatedWeightG), "
    "합산 탄수화물(carbsG)/단백질(proteinG)/지방(fatG)을 이 JSON 형식으로 답해줘. "
    "리조또와 아란치니처럼 조리법이 다른 유사 음식을 헷갈리지 않도록, "
    "재료·조리 형태·모양을 꼼꼼히 살펴 최대한 구체적인 이름으로 답해줘."
)


_TEXT_PROMPT = (
    "사용자가 사진 없이 음식 이름과 양을 직접 입력했어. 이 정보만으로 100g당 예상 "
    "칼로리(kcal), 입력된 양을 그램(g)으로 환산한 추정 총 중량, 100g당 예상 "
    "탄수화물(g)/단백질(g)/지방(g)을 JSON으로만 답해줘: "
    "{foodName, caloriesPer100g, estimatedWeightG, carbsG, proteinG, fatG}. "
    "foodName은 사용자가 입력한 이름을 더 명확하게 다듬어서(오탈자 교정 등) 반환해줘. "
    "estimatedWeightG는 사용자가 입력한 '양+단위'를 그 음식의 일반적인 밀도/구성을 "
    "고려해 그램(g) 단위로 환산한 값이어야 해(예: 단위가 'piece'면 그 음식 1개의 "
    "평균 중량 x 개수, 'serving'이면 일반적인 1인분 중량 x 인분 수, 'ml'이면 그 "
    "음식의 비중을 고려해 g으로 환산, 'g'이면 입력값을 그대로 사용)."
)


def _build_text_prompt(food_name: str, amount: float, unit: str, language: str | None) -> str:
    unit_label = {"g": "그램(g)", "ml": "밀리리터(ml)", "serving": "인분", "piece": "개"}.get(
        unit, unit
    )
    prompt = (
        f"{_TEXT_PROMPT} 사용자 입력 — 음식 이름: '{food_name}', 양: {amount}{unit_label}."
    )
    if language:
        prompt += (
            f" 응답 중 foodName 값은 반드시 언어 코드 '{language}'에 해당하는 언어로 답해줘. "
            "이 언어 코드를 모르거나 지원하지 않는다면 영어로 답해줘. "
            "caloriesPer100g, estimatedWeightG, carbsG, proteinG, fatG는 언어와 무관하게 "
            "숫자만 그대로 반환하고, 단위나 설명 문구는 붙이지 마."
        )
    return prompt


def _build_prompt(hint: str | None, language: str | None) -> str:
    prompt = _PROMPT

    if language:
        prompt += (
            f" 응답 중 foodName 값은 반드시 언어 코드 '{language}'에 해당하는 언어로 답해줘. "
            "이 언어 코드를 모르거나 지원하지 않는다면 영어로 답해줘. "
            "caloriesPer100g, estimatedWeightG, carbsG, proteinG, fatG는 언어와 무관하게 "
            "숫자만 그대로 반환하고, 단위나 설명 문구는 붙이지 마."
        )

    if hint:
        prompt += (
            f" 사용자가 제공한 음식명 힌트: {hint}. 이 정보를 참고해서 정확한 이름과 "
            "칼로리를 답해줘. 사진과 힌트가 명백히 다르면 사진을 우선해줘."
        )
        if language:
            prompt += (
                " 힌트가 어떤 언어로 적혀 있든 그건 참고용일 뿐이고, foodName의 최종 응답 "
                f"언어는 위에서 지정한 '{language}'를 그대로 따라야 해(힌트 언어로 답하지 마)."
            )

    return prompt


def _init_model() -> genai.GenerativeModel:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY 환경변수가 설정되지 않았습니다.")
    genai.configure(api_key=api_key)
    logger.info("Gemini 모델: %s (timeout %.0fs)", _GEMINI_MODEL, _GEMINI_TIMEOUT_SECONDS)
    return genai.GenerativeModel(_GEMINI_MODEL)


_model = _init_model()


# ── 응답 문구 ─────────────────────────────────────────────────────────────
# 클라이언트에는 원인을 짐작할 수 있는 일반 문구만 돌려주고, 상세는 서버 로그에만 남긴다.
_MSG_UNAUTHORIZED = "unauthorized"
_MSG_MISCONFIGURED = "서버 설정 오류로 요청을 처리할 수 없습니다."
_MSG_RATE_LIMITED = "요청이 너무 잦아요. 잠시 후 다시 시도해 주세요."
_MSG_DAILY_LIMIT = "오늘 사용 횟수를 모두 사용했어요. 내일 다시 이용해 주세요."
_MSG_USAGE_STORE_ERROR = "일시적인 서버 오류로 요청을 처리하지 못했어요. 잠시 후 다시 시도해 주세요."
_MSG_GEMINI_RATE_LIMITED = "Gemini 요청 한도(rate limit)에 도달했습니다. 잠시 후 다시 시도해주세요."
_MSG_GEMINI_TIMEOUT = "음식 인식 시간이 초과됐어요. 잠시 후 다시 시도해 주세요."
_MSG_GEMINI_FAILED = "음식 인식 서버에 일시적인 문제가 생겼어요. 잠시 후 다시 시도해 주세요."
_MSG_PARSE_FAILED = "인식 결과를 해석하지 못했어요. 다시 시도해 주세요."
_MSG_TOO_LARGE = "요청 본문이 너무 큽니다."


def _error_summary(exc: BaseException) -> str:
    """로그용 예외 요약. 예외 메시지에 요청 내용이 섞여 길게 남지 않도록 자른다."""
    return f"{type(exc).__name__}: {str(exc)[:200]}"


class _GeminiCallError(Exception):
    """Gemini 호출 실패를 엔드포인트 핸들러까지 (HTTP 상태 코드, 사용자용 메시지)로
    들고 올라간다. rate limit(429)·타임아웃(504)·그 외 API 오류(502)를 구분해 응답 상태
    코드와 로그 모두에 반영한다."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def _call_gemini(content, *, endpoint: str):
    """Gemini 호출 + 결과 로깅을 한 곳에 모은다. outcome(success/rate_limited/timeout/
    api_error/unexpected_error)과 소요시간을 남겨서, 나중에 로그만으로 실패 원인별
    비율(특히 429 비율)을 집계할 수 있게 한다. 캐시 히트(cache_hit)·한도 초과
    (daily_limit_exceeded)·파싱 실패(parse_failed)는 _recognize_with_limits가 같은 형식으로
    남긴다. 로그에는 사진·프롬프트·응답 원문을 남기지 않는다.

    SDK 기본값은 타임아웃 600초 + 503 자동 재시도라 워커를 오래 붙잡을 수 있어서,
    타임아웃을 짧게 두고 재시도는 끈다(retry=None)."""
    start = time.monotonic()
    try:
        response = _model.generate_content(
            content,
            request_options={"timeout": _GEMINI_TIMEOUT_SECONDS, "retry": None},
        )
        text = response.text or ""
    except ResourceExhausted as exc:
        elapsed_ms = (time.monotonic() - start) * 1000
        logger.warning(
            "gemini_call endpoint=%s outcome=rate_limited elapsed_ms=%.0f error=%s",
            endpoint, elapsed_ms, _error_summary(exc),
        )
        raise _GeminiCallError(429, _MSG_GEMINI_RATE_LIMITED) from exc
    except DeadlineExceeded as exc:
        elapsed_ms = (time.monotonic() - start) * 1000
        logger.error(
            "gemini_call endpoint=%s outcome=timeout elapsed_ms=%.0f timeout_s=%.0f",
            endpoint, elapsed_ms, _GEMINI_TIMEOUT_SECONDS,
        )
        raise _GeminiCallError(504, _MSG_GEMINI_TIMEOUT) from exc
    except GoogleAPICallError as exc:
        elapsed_ms = (time.monotonic() - start) * 1000
        logger.error(
            "gemini_call endpoint=%s outcome=api_error status=%s elapsed_ms=%.0f error=%s",
            endpoint, getattr(exc, "code", None), elapsed_ms, _error_summary(exc),
        )
        raise _GeminiCallError(502, _MSG_GEMINI_FAILED) from exc
    except Exception as exc:
        # response.text가 안전 필터 차단 등으로 ValueError를 던지는 경우도 여기로 온다.
        elapsed_ms = (time.monotonic() - start) * 1000
        logger.error(
            "gemini_call endpoint=%s outcome=unexpected_error elapsed_ms=%.0f error=%s",
            endpoint, elapsed_ms, _error_summary(exc),
        )
        raise _GeminiCallError(502, _MSG_GEMINI_FAILED) from exc

    elapsed_ms = (time.monotonic() - start) * 1000
    logger.info("gemini_call endpoint=%s outcome=success elapsed_ms=%.0f", endpoint, elapsed_ms)
    return text


def _today_kst() -> datetime.date:
    return datetime.datetime.now(_KST).date()


class _MemoryUsageStore:
    """DATABASE_URL이 없을 때(로컬 개발 등) 쓰는 대체 카운터이자, IP별 일일 카운터(항상
    메모리). 프로세스 메모리에만 있어 재시작 시 초기화되고, gunicorn 워커가 여러 개면
    워커마다 따로 센다."""

    def __init__(self):
        self._lock = threading.Lock()
        self._counts: dict[tuple[str, datetime.date, str], int] = {}
        self._pruned_for: datetime.date | None = None

    def _prune(self, day: datetime.date) -> None:
        # 지난 날짜 카운트는 날짜가 바뀐 뒤 처음 한 번만 버린다(메모리가 무한히 늘지 않게).
        if self._pruned_for != day:
            self._counts = {k: v for k, v in self._counts.items() if k[1] >= day}
            self._pruned_for = day

    def try_acquire(self, client_key: str, day: datetime.date, kind: str, limit: int) -> bool:
        with self._lock:
            self._prune(day)
            key = (client_key, day, kind)
            used = self._counts.get(key, 0)
            if used >= limit:
                return False
            self._counts[key] = used + 1
            return True

    def refund(self, client_key: str, day: datetime.date, kind: str) -> None:
        with self._lock:
            key = (client_key, day, kind)
            if self._counts.get(key, 0) > 0:
                self._counts[key] -= 1

    def get_counts(self, client_key: str, day: datetime.date) -> dict[str, int]:
        with self._lock:
            return {k[2]: v for k, v in self._counts.items() if k[0] == client_key and k[1] == day}


class _PostgresUsageStore:
    """일일 사용 횟수를 PostgreSQL에 저장해 서버 재시작/재배포에도 유지한다.
    차감은 INSERT ... ON CONFLICT 한 문장으로 처리해 동시 요청에도 한도를 넘지 않는다.
    서버 전체 총량도 client_key=_GLOBAL_CLIENT_KEY 행으로 같은 테이블에 센다."""

    def __init__(self, database_url: str):
        from psycopg_pool import ConnectionPool

        self._pool = ConnectionPool(
            database_url, min_size=1, max_size=4, open=True, timeout=5,
            kwargs={"autocommit": True},
        )
        self._last_cleanup_day: datetime.date | None = None
        try:
            self._create_table()
            self._cleanup(_today_kst())
        except Exception:
            # 풀을 닫지 않으면 백그라운드 워커가 접속을 계속 재시도한다.
            self._pool.close()
            raise

    def _create_table(self) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_usage (
                    client_key TEXT NOT NULL,
                    usage_date DATE NOT NULL,
                    kind TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (client_key, usage_date, kind)
                )
                """
            )

    def _cleanup(self, day: datetime.date) -> None:
        """보관 기간(_USAGE_RETENTION_DAYS)이 지난 행을 지운다. 개인정보처리방침에 "해시는
        7일 뒤 삭제"라고 안내하므로, 기동 시뿐 아니라 날짜가 바뀐 뒤 첫 요청 때도 실행한다."""
        with self._pool.connection() as conn:
            conn.execute(
                "DELETE FROM daily_usage WHERE usage_date <= %s",
                (day - datetime.timedelta(days=_USAGE_RETENTION_DAYS),),
            )
        self._last_cleanup_day = day

    def try_acquire(self, client_key: str, day: datetime.date, kind: str, limit: int) -> bool:
        if day != self._last_cleanup_day:
            self._cleanup(day)
        with self._pool.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO daily_usage (client_key, usage_date, kind, count)
                VALUES (%s, %s, %s, 1)
                ON CONFLICT (client_key, usage_date, kind)
                DO UPDATE SET count = daily_usage.count + 1
                WHERE daily_usage.count < %s
                RETURNING count
                """,
                (client_key, day, kind, limit),
            ).fetchone()
        return row is not None

    def refund(self, client_key: str, day: datetime.date, kind: str) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                "UPDATE daily_usage SET count = count - 1 "
                "WHERE client_key = %s AND usage_date = %s AND kind = %s AND count > 0",
                (client_key, day, kind),
            )

    def get_counts(self, client_key: str, day: datetime.date) -> dict[str, int]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT kind, count FROM daily_usage WHERE client_key = %s AND usage_date = %s",
                (client_key, day),
            ).fetchall()
        return {kind: count for kind, count in rows}


def _init_usage_store():
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        logger.warning("DATABASE_URL 미설정 — 일일 사용 횟수를 메모리에만 저장합니다(재시작 시 초기화).")
        return _MemoryUsageStore()
    try:
        return _PostgresUsageStore(database_url)
    except Exception as exc:
        # DB가 아직 준비 안 됐다고 서버 전체가 못 뜨면 인식 기능이 통째로 죽으므로,
        # 메모리 카운터로라도 계속 서비스한다(메모리 카운터도 한도는 그대로 적용된다).
        logger.error("PostgreSQL 연결 실패 — 메모리 카운터로 대체합니다: %s", _error_summary(exc))
        return _MemoryUsageStore()


_usage_store = _init_usage_store()
# IP별 일일 카운터는 개인정보처리방침에 DB 보관 항목으로 적혀 있지 않아 메모리에만 둔다.
_ip_usage_store = _MemoryUsageStore()


class _SlidingWindowLimiter:
    """키(IP 해시)별 최근 window_seconds 동안의 요청 수를 제한한다. 프로세스 메모리에만 있다."""

    def __init__(self, limit: int, window_seconds: float, max_keys: int = 50_000):
        self.limit = limit
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._lock = threading.Lock()
        self._hits: dict[str, collections.deque] = {}

    def check(self, key: str, now: float | None = None) -> tuple[bool, int]:
        """(허용 여부, 거절 시 Retry-After 초)."""
        if self.limit <= 0:
            return True, 0
        now = time.monotonic() if now is None else now
        cutoff = now - self.window_seconds
        with self._lock:
            hits = self._hits.get(key)
            if hits is None:
                if len(self._hits) >= self.max_keys:
                    self._evict(cutoff)
                hits = self._hits[key] = collections.deque()
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= self.limit:
                retry_after = max(int(math.ceil(hits[0] + self.window_seconds - now)), 1)
                return False, retry_after
            hits.append(now)
            return True, 0

    def _evict(self, cutoff: float) -> None:
        self._hits = {k: v for k, v in self._hits.items() if v and v[-1] > cutoff}
        if len(self._hits) >= self.max_keys:
            # 그래도 넘치면(대량의 IP로 공격) 오래된 절반을 버린다.
            items = sorted(self._hits.items(), key=lambda kv: kv[1][-1])
            self._hits = dict(items[len(items) // 2:])


_ip_rate_limiter = _SlidingWindowLimiter(_IP_RATE_LIMIT_PER_MINUTE, 60.0)


class _ResponseCache:
    """같은 사진(바이트 해시)이나 같은 음식명+양 조합 요청은 Gemini를 다시 부르지 않고
    이전 결과로 바로 응답한다. 캐시 히트는 일일 횟수에 포함하지 않는다.
    결과 JSON만 메모리에 두고(사진 원본은 보관하지 않음), 오래 안 쓰인 항목부터 밀어낸다."""

    def __init__(self, max_entries: int):
        self.max_entries = max_entries
        self._lock = threading.Lock()
        self._data: collections.OrderedDict[str, dict] = collections.OrderedDict()

    def get(self, key: str) -> dict | None:
        with self._lock:
            value = self._data.get(key)
            if value is not None:
                self._data.move_to_end(key)
            return value

    def put(self, key: str, value: dict) -> None:
        if self.max_entries <= 0:
            return
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self.max_entries:
                self._data.popitem(last=False)


_response_cache = _ResponseCache(_CACHE_MAX_ENTRIES)


def _cache_key(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode("utf-8")).hexdigest()


def _hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _client_ip() -> str:
    """ProxyFix가 신뢰할 프록시 수만큼 X-Forwarded-For를 반영한 remote_addr."""
    return request.remote_addr or "unknown"


def _ip_key() -> str:
    return _hash_key(f"ip:{_client_ip()}")


def _client_key() -> str:
    """기기별 일일 제한 집계 키. 앱이 보내는 X-User-Id(온보딩 때 생성된 임의 UUID)를 쓰고,
    헤더가 없는 구버전 앱은 클라이언트 IP로 대신 센다. 원문 대신 해시만 보관/로깅한다."""
    user_id = (request.headers.get("X-User-Id") or "").strip()[:64]
    if user_id:
        return _hash_key(f"uid:{user_id}")
    return _hash_key(f"ip:{_client_ip()}")


_forwarded_shape_logged = False


@app.before_request
def _log_forwarded_shape_once():
    """TRUSTED_PROXY_COUNT가 실제 프록시 구성과 맞는지 확인할 수 있도록, 프로세스당 한 번
    X-Forwarded-For 항목 수만 남긴다(IP 값은 남기지 않음). Railway 엣지 1단이면 정상
    요청에서 1이 찍혀야 한다."""
    global _forwarded_shape_logged
    if _forwarded_shape_logged or request.path == "/health":
        return None
    _forwarded_shape_logged = True
    orig = request.environ.get("werkzeug.proxy_fix.orig", {})
    forwarded = orig.get("HTTP_X_FORWARDED_FOR", request.headers.get("X-Forwarded-For", "")) or ""
    entries = len([p for p in forwarded.split(",") if p.strip()])
    logger.info("forwarded_for_entries=%d trusted_proxy_count=%d", entries, _TRUSTED_PROXY_COUNT)
    return None


def _check_auth():
    """인증 실패 시 Flask 응답을, 통과 시 None을 돌려준다. PROXY_API_KEY가 서버에 없으면
    열어 두지 않고 거절한다(fail-closed). 헤더 이름(X-API-Key)과 401 응답은 기존 앱과 같다."""
    if not _PROXY_API_KEY:
        logger.error("auth outcome=misconfigured path=%s (PROXY_API_KEY 미설정)", request.path)
        return jsonify(error=_MSG_MISCONFIGURED), 503
    supplied = request.headers.get("X-API-Key") or ""
    if not hmac.compare_digest(supplied.encode("utf-8"), _PROXY_API_KEY.encode("utf-8")):
        return jsonify(error=_MSG_UNAUTHORIZED), 401
    return None


def _check_ip_rate(endpoint: str):
    allowed, retry_after = _ip_rate_limiter.check(_ip_key())
    if allowed:
        return None
    logger.warning("gemini_call endpoint=%s outcome=ip_rate_limited retry_after=%d", endpoint, retry_after)
    # 앱은 429를 "잠시 후 다시 시도" 안내로 처리한다.
    response = jsonify(error=_MSG_RATE_LIMITED, code="rate_limited")
    response.headers["Retry-After"] = str(retry_after)
    return response, 429


def _guard(endpoint: str, *, max_body: int | None = None):
    """인증 → (선택) 엔드포인트별 본문 크기 → IP 분당 제한. 본문은 아직 읽지 않은 상태다."""
    denied = _check_auth()
    if denied is not None:
        return denied
    if max_body is not None and request.content_length is not None and request.content_length > max_body:
        return jsonify(error=_MSG_TOO_LARGE), 413
    return _check_ip_rate(endpoint)


@app.errorhandler(RequestEntityTooLarge)
def _too_large(_exc):
    logger.warning("request outcome=too_large path=%s content_length=%s", request.path, request.content_length)
    return jsonify(error=_MSG_TOO_LARGE), 413


@app.errorhandler(500)
def _internal_error(_exc):
    return jsonify(error=_MSG_USAGE_STORE_ERROR), 500


def _usage_summary(client_key: str) -> dict:
    """앱의 "오늘 남은 사진 인식 2/3" 표시용. limit이 0 이하(무제한)면 remaining은 null."""
    try:
        counts = _usage_store.get_counts(client_key, _today_kst())
    except Exception as exc:
        logger.error("usage_store get_counts 실패: %s", _error_summary(exc))
        counts = {}
    summary = {}
    for kind, limit in _DAILY_LIMITS.items():
        used = counts.get(kind, 0)
        summary[kind] = {
            "used": used,
            "limit": limit,
            "remaining": max(limit - used, 0) if limit > 0 else None,
        }
    return summary


def _daily_limit_exceeded_response(endpoint: str, kind: str, client_key: str, scope: str, limit: int):
    logger.warning(
        "gemini_call endpoint=%s outcome=daily_limit_exceeded kind=%s scope=%s client=%s limit=%d",
        endpoint, kind, scope, client_key, limit,
    )
    # 429는 "잠시 후 재시도 가능"에 이미 쓰고 있어서, "오늘은 더 못 씀"을 앱이 구분할 수
    # 있도록 별도 상태 코드(403)와 code 필드를 쓴다. 기기·IP·서버 전체 한도 모두 같은 형식이라
    # 기존 앱이 그대로 "내일 다시" 안내를 보여준다(scope는 기존 앱이 무시하는 추가 필드).
    return (
        jsonify(
            error=_MSG_DAILY_LIMIT,
            code="daily_limit_exceeded",
            scope=scope,
            usage=_usage_summary(client_key),
        ),
        403,
    )


class _QuotaStoreError(Exception):
    pass


def _release(acquired, day: datetime.date, kind: str, *, include_global: bool) -> None:
    for store, key, scope in reversed(acquired):
        if scope == "global" and not include_global:
            continue
        try:
            store.refund(key, day, kind)
        except Exception as exc:
            logger.error("usage_store refund 실패 scope=%s: %s", scope, _error_summary(exc))


def _acquire_quotas(kind: str, client_key: str, ip_key: str, day: datetime.date):
    """기기 → IP → 서버 전체 순서로 하루 한도를 차감한다. 하나라도 넘으면 앞서 차감한 것을
    되돌리고 (넘은 scope, 그 한도)를 돌려준다. 저장소 오류는 _QuotaStoreError로 올린다."""
    checks = (
        (_usage_store, client_key, _DAILY_LIMITS[kind], "device"),
        (_ip_usage_store, ip_key, _IP_DAILY_LIMITS[kind], "ip"),
        (_usage_store, _GLOBAL_CLIENT_KEY, _GLOBAL_DAILY_LIMITS[kind], "global"),
    )
    acquired = []
    for store, key, limit, scope in checks:
        if limit <= 0:
            continue
        try:
            ok = store.try_acquire(key, day, kind, limit)
        except Exception as exc:
            logger.error("usage_store try_acquire 실패 scope=%s — 요청 거절: %s", scope, _error_summary(exc))
            _release(acquired, day, kind, include_global=True)
            raise _QuotaStoreError() from exc
        if not ok:
            _release(acquired, day, kind, include_global=True)
            return (scope, limit), []
        acquired.append((store, key, scope))
    return None, acquired


def _recognize_with_limits(content, *, endpoint: str, kind: str, cache_key: str):
    """캐시 확인 → 하루 한도 차감 → Gemini 호출 → 파싱 → 캐시 저장까지 공통 처리하고
    Flask 응답 (body, status)을 돌려준다. Gemini 오류 시 기기·IP 차감은 사용자 탓이 아니므로
    되돌리고, 서버 전체 총량은 과금됐을 수 있어 그대로 둔다."""
    client_key = _client_key()

    cached = _response_cache.get(cache_key)
    if cached is not None:
        logger.info("gemini_call endpoint=%s outcome=cache_hit", endpoint)
        return jsonify({**cached, "usage": _usage_summary(client_key)}), 200

    day = _today_kst()
    try:
        exceeded, acquired = _acquire_quotas(kind, client_key, _ip_key(), day)
    except _QuotaStoreError:
        return jsonify(error=_MSG_USAGE_STORE_ERROR), 503
    if exceeded is not None:
        scope, limit = exceeded
        return _daily_limit_exceeded_response(endpoint, kind, client_key, scope, limit)

    try:
        text = _call_gemini(content, endpoint=endpoint)
    except _GeminiCallError as exc:
        _release(acquired, day, kind, include_global=False)
        return jsonify(error=exc.message), exc.status_code

    parsed = _parse_food_json(text)
    if parsed is None:
        logger.error("gemini_call endpoint=%s outcome=parse_failed response_chars=%d", endpoint, len(text))
        return jsonify(error=_MSG_PARSE_FAILED), 502

    _response_cache.put(cache_key, parsed)
    return jsonify({**parsed, "usage": _usage_summary(client_key)}), 200


def _parse_food_json(text: str) -> dict | None:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        # ```json { ... } ``` 형태의 코드펜스로 감싸서 오는 경우 제거
        cleaned = cleaned.strip("`").strip()
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].strip()

    try:
        data = json.loads(cleaned)
    except (json.JSONDecodeError, TypeError):
        return None

    required_keys = ("foodName", "caloriesPer100g", "estimatedWeightG")
    if not isinstance(data, dict) or not all(key in data for key in required_keys):
        return None

    return {
        "foodName": data["foodName"],
        "caloriesPer100g": data["caloriesPer100g"],
        "estimatedWeightG": data["estimatedWeightG"],
        # 탄단지는 구형 프롬프트 응답과의 호환을 위해 없으면 0으로 채운다.
        "carbsG": data.get("carbsG", 0),
        "proteinG": data.get("proteinG", 0),
        "fatG": data.get("fatG", 0),
    }


class _BadImage(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


_PIL_MIME = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
# 0.1.4 이전 앱은 자체 디코더가 못 읽은 HEIC/HEIF 원본을 그대로 올린다(Pillow 기본 빌드는
# HEIF를 못 읽어 해상도 확인 없이 바이트 상한만 적용해 그대로 넘긴다).
_HEIF_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"}


def _prepare_image(data: bytes) -> tuple[bytes, str]:
    """Gemini로 보낼 (바이트, MIME). 긴 변이 IMAGE_MAX_DIMENSION 이하면 원본 그대로(현재 앱의
    768px JPEG는 바이트가 바뀌지 않음), 넘으면 서버에서 그 크기로 줄여 JPEG로 다시 만든다."""
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in _HEIF_BRANDS:
        return data, "image/heic"
    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = img.format
            if fmt not in _PIL_MIME:
                raise _BadImage("지원하지 않는 이미지 형식입니다.")
            width, height = img.size
            if _IMAGE_MAX_PIXELS > 0 and width * height > _IMAGE_MAX_PIXELS:
                raise _BadImage("이미지 해상도가 너무 큽니다.")
            if _IMAGE_MAX_DIMENSION <= 0 or max(width, height) <= _IMAGE_MAX_DIMENSION:
                return data, _PIL_MIME[fmt]
            if fmt == "JPEG":
                # 디코딩 단계에서 1/2, 1/4… 로 줄여 읽어 메모리·CPU를 아낀다.
                img.draft("RGB", (_IMAGE_MAX_DIMENSION, _IMAGE_MAX_DIMENSION))
            resized = ImageOps.exif_transpose(img)
            resized.thumbnail((_IMAGE_MAX_DIMENSION, _IMAGE_MAX_DIMENSION))
            if resized.mode != "RGB":
                resized = resized.convert("RGB")
            out = io.BytesIO()
            resized.save(out, format="JPEG", quality=85)
            return out.getvalue(), "image/jpeg"
    except _BadImage:
        raise
    except Exception as exc:
        # UnidentifiedImageError, DecompressionBombError, 잘린 파일 등.
        logger.warning("image outcome=unreadable error=%s", type(exc).__name__)
        raise _BadImage("이미지를 읽을 수 없습니다.") from exc


@app.get("/health")
def health():
    return jsonify(status="ok")


@app.get("/usage")
def usage():
    """앱 화면의 "오늘 남은 횟수" 표시용. 차감 없이 오늘(KST) 사용량만 돌려준다."""
    denied = _check_auth()
    if denied is not None:
        return denied
    return jsonify(usage=_usage_summary(_client_key()))


@app.post("/recognize")
def recognize():
    denied = _guard("recognize")
    if denied is not None:
        return denied

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or "image" not in payload:
        return jsonify(error="'image' 필드(base64 문자열)가 필요합니다."), 400

    raw_b64 = payload["image"]
    if isinstance(raw_b64, str) and raw_b64.strip().startswith("data:") and "," in raw_b64:
        raw_b64 = raw_b64.split(",", 1)[1]  # data:image/jpeg;base64,... 형태 허용

    try:
        image_bytes = base64.b64decode(raw_b64, validate=True)
    except (binascii.Error, ValueError, TypeError):
        return jsonify(error="base64 디코딩 실패"), 400

    if not image_bytes:
        return jsonify(error="빈 이미지입니다."), 400
    if _IMAGE_MAX_BYTES > 0 and len(image_bytes) > _IMAGE_MAX_BYTES:
        return jsonify(error=f"이미지가 너무 큽니다 (최대 {_IMAGE_MAX_BYTES // (1024 * 1024)}MB)."), 400

    try:
        gemini_bytes, mime_type = _prepare_image(image_bytes)
    except _BadImage as exc:
        return jsonify(error=exc.message), 400

    hint = payload.get("hint")
    if not isinstance(hint, str):
        hint = None
    else:
        hint = hint.strip()[:100] or None

    language = payload.get("language")
    if not isinstance(language, str):
        language = None
    else:
        # 언어 코드는 짧다(예: "ko", "zh-Hant") — 프롬프트에 그대로 삽입되므로 길이를
        # 넉넉히 제한해 이상한 입력이 프롬프트를 부풀리는 걸 막는다.
        language = language.strip()[:10] or None

    return _recognize_with_limits(
        [_build_prompt(hint, language), {"mime_type": mime_type, "data": gemini_bytes}],
        endpoint="recognize",
        kind="photo",
        cache_key=_cache_key("photo", hashlib.sha256(image_bytes).hexdigest(), hint, language),
    )


@app.post("/recognize-text")
def recognize_text():
    """빠른측정모드 "직접 입력" 경로: 사진 없이 음식 이름+양만으로 추정한다."""
    denied = _guard("recognize-text", max_body=_MAX_TEXT_BODY_BYTES)
    if denied is not None:
        return denied

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not payload:
        return jsonify(error="요청 본문이 필요합니다."), 400

    food_name = payload.get("foodName")
    if not isinstance(food_name, str) or not food_name.strip():
        return jsonify(error="'foodName' 필드(문자열)가 필요합니다."), 400
    food_name = food_name.strip()[:100]

    amount = payload.get("amount")
    if (
        isinstance(amount, bool)
        or not isinstance(amount, (int, float))
        or not math.isfinite(amount)
        or amount <= 0
    ):
        return jsonify(error="'amount' 필드(0보다 큰 숫자)가 필요합니다."), 400

    unit = payload.get("unit")
    if unit not in ("g", "ml", "serving", "piece"):
        return jsonify(error="'unit' 필드는 g/ml/serving/piece 중 하나여야 합니다."), 400

    language = payload.get("language")
    if not isinstance(language, str):
        language = None
    else:
        language = language.strip()[:10] or None

    return _recognize_with_limits(
        _build_text_prompt(food_name, amount, unit, language),
        endpoint="recognize-text",
        kind="text",
        # 대소문자/공백 차이만 있는 같은 음식명+양 조합은 같은 요청으로 본다.
        cache_key=_cache_key("text", " ".join(food_name.lower().split()), float(amount), unit, language),
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
