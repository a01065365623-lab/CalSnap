"""backend/app.py 테스트. Gemini는 가짜 모델로 바꿔 네트워크·비용 없이 돈다.

실행: pip install -r requirements-dev.txt && python -m pytest tests
"""
import base64
import importlib
import io
import json
import logging
import sys

import pytest
from google.api_core.exceptions import DeadlineExceeded, InternalServerError, ResourceExhausted
from PIL import Image

PROXY_KEY = "test-proxy-key"
OK_JSON = json.dumps({
    "foodName": "김치찌개", "caloriesPer100g": 90, "estimatedWeightG": 400,
    "carbsG": 6, "proteinG": 8, "fatG": 4,
})


class _FakeResponse:
    def __init__(self, text):
        self._text = text

    @property
    def text(self):
        if isinstance(self._text, Exception):
            raise self._text
        return self._text


class FakeModel:
    """generate_content 호출을 기록하고, result(문자열/예외)를 돌려준다."""

    def __init__(self):
        self.calls = []
        self.result = OK_JSON
        self.response_text = None  # response.text 접근 시 던질 예외(안전 필터 차단 흉내)

    def generate_content(self, content, request_options=None):
        self.calls.append({"content": content, "request_options": request_options})
        if isinstance(self.result, Exception):
            raise self.result
        return _FakeResponse(self.response_text if self.response_text is not None else self.result)


def _load(monkeypatch, **env):
    base = {"GEMINI_API_KEY": "dummy-not-a-real-key", "PROXY_API_KEY": PROXY_KEY}
    base.update(env)
    for name in ("DATABASE_URL",):
        monkeypatch.delenv(name, raising=False)
    for name, value in base.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, str(value))
    sys.modules.pop("app", None)
    mod = importlib.import_module("app")
    fake = FakeModel()
    monkeypatch.setattr(mod, "_model", fake)
    mod.app.config["TESTING"] = True
    return mod, fake, mod.app.test_client()


@pytest.fixture
def server(monkeypatch):
    def factory(**env):
        return _load(monkeypatch, **env)
    return factory


_counter = [0]


def jpeg(size=(768, 576), color=None):
    """매번 다른 바이트의 JPEG(캐시에 안 걸리게 색을 바꾼다)."""
    _counter[0] += 1
    c = color or ((_counter[0] * 37) % 256, (_counter[0] * 91) % 256, 120)
    buf = io.BytesIO()
    Image.new("RGB", size, c).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def headers(user="device-1", ip="203.0.113.10", key=PROXY_KEY):
    h = {"X-Forwarded-For": ip}
    if key is not None:
        h["X-API-Key"] = key
    if user is not None:
        h["X-User-Id"] = user
    return h


def post_photo(client, data=None, **kw):
    body = {"image": base64.b64encode(data if data is not None else jpeg()).decode(), "language": "ko"}
    return client.post("/recognize", json=body, headers=headers(**kw))


def post_text(client, name="라면", **kw):
    return client.post(
        "/recognize-text",
        json={"foodName": name, "amount": 1, "unit": "piece", "language": "ko"},
        headers=headers(**kw),
    )


# ── 정상 요청 회귀 ───────────────────────────────────────────────────────

def test_photo_success_keeps_response_shape(server):
    mod, fake, client = server()
    img = jpeg()
    res = post_photo(client, img)
    assert res.status_code == 200
    body = res.get_json()
    for key in ("foodName", "caloriesPer100g", "estimatedWeightG", "carbsG", "proteinG", "fatG"):
        assert key in body
    assert body["usage"]["photo"] == {"used": 1, "limit": 3, "remaining": 2}
    assert body["usage"]["text"] == {"used": 0, "limit": 20, "remaining": 20}
    # 768px 앱 업로드는 바이트 그대로, MIME도 기존과 같은 image/jpeg.
    part = fake.calls[0]["content"][1]
    assert part == {"mime_type": "image/jpeg", "data": img}
    assert fake.calls[0]["request_options"] == {"timeout": 25.0, "retry": None}


def test_text_success_and_usage_endpoint(server):
    _, _, client = server()
    res = post_text(client)
    assert res.status_code == 200
    assert res.get_json()["usage"]["text"]["used"] == 1
    res = client.get("/usage", headers=headers())
    assert res.status_code == 200
    assert res.get_json()["usage"]["text"]["used"] == 1


def test_cache_hit_does_not_count(server):
    _, fake, client = server()
    img = jpeg()
    assert post_photo(client, img).status_code == 200
    res = post_photo(client, img)
    assert res.status_code == 200
    assert res.get_json()["usage"]["photo"]["used"] == 1
    assert len(fake.calls) == 1


def test_data_uri_prefix_still_accepted(server):
    _, _, client = server()
    body = {"image": "data:image/jpeg;base64," + base64.b64encode(jpeg()).decode()}
    assert client.post("/recognize", json=body, headers=headers()).status_code == 200


def test_old_app_without_user_id_counts_by_ip(server):
    _, _, client = server()
    for _ in range(3):
        assert post_photo(client, user=None).status_code == 200
    assert post_photo(client, user=None).status_code == 403


# ── 인증 ─────────────────────────────────────────────────────────────────

def test_wrong_or_missing_key_is_401(server):
    _, fake, client = server()
    assert post_photo(client, key="wrong").status_code == 401
    assert post_photo(client, key=None).status_code == 401
    assert client.get("/usage", headers=headers(key="wrong")).status_code == 401
    assert fake.calls == []


def test_missing_proxy_key_fails_closed(server):
    _, fake, client = server(PROXY_API_KEY=None)
    assert post_photo(client, key=None).status_code == 503
    assert post_photo(client, key="").status_code == 503
    assert post_text(client, key=None).status_code == 503
    assert client.get("/usage").status_code == 503
    assert client.get("/health").status_code == 200
    assert fake.calls == []


def test_models_debug_route_removed(server):
    _, _, client = server()
    assert client.get("/models", headers=headers()).status_code == 404


# ── 하루 한도 ─────────────────────────────────────────────────────────────

def test_device_daily_limit_uses_existing_403_format(server):
    _, fake, client = server()
    for _ in range(3):
        assert post_photo(client).status_code == 200
    res = post_photo(client)
    assert res.status_code == 403
    body = res.get_json()
    assert body["code"] == "daily_limit_exceeded"
    assert body["usage"]["photo"] == {"used": 3, "limit": 3, "remaining": 0}
    assert len(fake.calls) == 3


def test_rotating_user_id_hits_ip_daily_limit(server):
    _, fake, client = server(IP_DAILY_LIMIT_PHOTO=5, IP_RATE_LIMIT_PER_MINUTE=0)
    for i in range(5):
        assert post_photo(client, user=f"rotated-{i}").status_code == 200
    res = post_photo(client, user="rotated-new")
    assert res.status_code == 403
    assert res.get_json()["code"] == "daily_limit_exceeded"
    assert res.get_json()["scope"] == "ip"
    # 다른 IP는 영향 없음
    assert post_photo(client, user="other", ip="198.51.100.7").status_code == 200
    assert len(fake.calls) == 6


def test_global_daily_cap(server):
    _, fake, client = server(GLOBAL_DAILY_LIMIT_PHOTO=2)
    assert post_photo(client, user="a", ip="198.51.100.1").status_code == 200
    assert post_photo(client, user="b", ip="198.51.100.2").status_code == 200
    res = post_photo(client, user="c", ip="198.51.100.3")
    assert res.status_code == 403
    assert res.get_json()["scope"] == "global"
    # 거절된 요청은 기기 카운트를 남기지 않는다.
    assert res.get_json()["usage"]["photo"]["used"] == 0
    assert len(fake.calls) == 2
    # 텍스트 총량은 별개
    assert post_text(client, user="c", ip="198.51.100.3").status_code == 200


def test_limits_disabled_with_zero(server):
    _, _, client = server(DAILY_LIMIT_PHOTO=0, IP_DAILY_LIMIT_PHOTO=0, GLOBAL_DAILY_LIMIT_PHOTO=0,
                          IP_RATE_LIMIT_PER_MINUTE=0)
    for _ in range(12):
        assert post_photo(client).status_code == 200


# ── IP 분당 제한 · X-Forwarded-For ────────────────────────────────────────

def test_ip_rate_limit_per_minute(server):
    _, _, client = server(IP_RATE_LIMIT_PER_MINUTE=3, DAILY_LIMIT_TEXT=0)
    for i in range(3):
        assert post_text(client, name=f"음식{i}").status_code == 200
    res = post_text(client, name="음식x")
    assert res.status_code == 429
    assert res.get_json()["code"] == "rate_limited"
    assert int(res.headers["Retry-After"]) >= 1
    assert post_text(client, name="음식y", ip="198.51.100.9").status_code == 200


def test_rate_limit_counts_cache_hits(server):
    _, fake, client = server(IP_RATE_LIMIT_PER_MINUTE=2)
    img = jpeg()
    assert post_photo(client, img).status_code == 200
    assert post_photo(client, img).status_code == 200
    assert post_photo(client, img).status_code == 429
    assert len(fake.calls) == 1


def test_spoofed_forwarded_for_cannot_bypass(server):
    """클라이언트가 X-Forwarded-For 왼쪽을 바꿔도 Railway 엣지가 붙인 맨 오른쪽 값만 쓴다."""
    _, _, client = server(IP_RATE_LIMIT_PER_MINUTE=2, DAILY_LIMIT_TEXT=0)
    real = "203.0.113.50"
    for i in range(2):
        assert post_text(client, name=f"a{i}", ip=f"10.0.0.{i}, {real}").status_code == 200
    assert post_text(client, name="a9", ip=f"10.9.9.9, {real}").status_code == 429


def test_trusted_proxy_count_two(server):
    _, _, client = server(TRUSTED_PROXY_COUNT=2, IP_RATE_LIMIT_PER_MINUTE=1, DAILY_LIMIT_TEXT=0)
    assert post_text(client, name="a", ip="1.1.1.1, 203.0.113.60, 10.0.0.1").status_code == 200
    assert post_text(client, name="b", ip="9.9.9.9, 203.0.113.60, 10.0.0.1").status_code == 429


def test_sliding_window_unit(server):
    mod, _, _ = server()
    lim = mod._SlidingWindowLimiter(2, 60.0)
    assert lim.check("k", now=0)[0]
    assert lim.check("k", now=1)[0]
    ok, retry = lim.check("k", now=2)
    assert not ok and retry == 58
    assert lim.check("k", now=61)[0]


# ── 크기 제한 ─────────────────────────────────────────────────────────────

class _ExplodingStream(io.RawIOBase):
    """크기(size)만 알려주고, 실제로 읽으려 하면 테스트를 실패시키는 본문."""

    def __init__(self, size):
        super().__init__()
        self.size = size
        self.pos = 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=0):
        self.pos = self.size + offset if whence == 2 else offset
        return self.pos

    def readinto(self, b):
        raise AssertionError("본문을 읽으면 안 된다")


def test_oversized_body_rejected_before_reading(server):
    mod, fake, client = server()
    limit = mod.app.config["MAX_CONTENT_LENGTH"]
    res = client.post(
        "/recognize",
        input_stream=_ExplodingStream(limit + 1),
        content_type="application/json",
        headers=headers(),
    )
    assert res.status_code == 413
    assert res.is_json and "error" in res.get_json()
    assert fake.calls == []


def test_text_endpoint_small_body_limit(server):
    _, fake, client = server()
    res = client.post(
        "/recognize-text",
        input_stream=_ExplodingStream(20 * 1024),
        content_type="application/json",
        headers=headers(),
    )
    assert res.status_code == 413
    assert fake.calls == []


def test_decoded_image_byte_cap(server):
    _, fake, client = server(IMAGE_MAX_BYTES=2000)
    res = post_photo(client, b"\xff\xd8" + b"0" * 2100)
    assert res.status_code == 400
    assert fake.calls == []


def test_large_image_is_downscaled_not_rejected(server):
    """구버전 앱(1024px 업로드)·원본 업로드도 계속 동작하되 Gemini에는 768px로 보낸다."""
    _, fake, client = server()
    res = post_photo(client, jpeg(size=(1024, 1365)))
    assert res.status_code == 200
    part = fake.calls[0]["content"][1]
    assert part["mime_type"] == "image/jpeg"
    with Image.open(io.BytesIO(part["data"])) as sent:
        assert max(sent.size) == 768


def test_png_passthrough_with_correct_mime(server):
    _, fake, client = server()
    buf = io.BytesIO()
    Image.new("RGB", (300, 200), (1, 2, 3)).save(buf, format="PNG")
    assert post_photo(client, buf.getvalue()).status_code == 200
    assert fake.calls[0]["content"][1]["mime_type"] == "image/png"


def test_heic_from_old_app_passes_through(server):
    _, fake, client = server()
    heic = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + b"\x00" * 64
    assert post_photo(client, heic).status_code == 200
    assert fake.calls[0]["content"][1]["mime_type"] == "image/heic"


def test_pixel_bomb_and_garbage_rejected(server):
    _, fake, client = server(IMAGE_MAX_PIXELS=1_000_000)
    assert post_photo(client, jpeg(size=(2000, 1000))).status_code == 400
    assert post_photo(client, b"not an image at all").status_code == 400
    buf = io.BytesIO()
    Image.new("RGB", (10, 10)).save(buf, format="GIF")
    assert post_photo(client, buf.getvalue()).status_code == 400
    assert fake.calls == []


# ── Gemini 오류 · 타임아웃 · 오류 노출 ─────────────────────────────────────

def test_timeout_returns_504_and_refunds_device_not_global(server):
    mod, fake, client = server()
    fake.result = DeadlineExceeded("deadline")
    res = post_photo(client)
    assert res.status_code == 504
    assert "deadline" not in res.get_data(as_text=True)
    assert res.get_json()["error"] == mod._MSG_GEMINI_TIMEOUT
    day = mod._today_kst()
    usage = client.get("/usage", headers=headers()).get_json()["usage"]
    assert usage["photo"]["used"] == 0
    assert mod._usage_store.get_counts(mod._GLOBAL_CLIENT_KEY, day)["photo"] == 1


def test_gemini_error_detail_not_exposed(server, caplog):
    mod, fake, client = server()
    fake.result = InternalServerError("upstream SECRET-DETAIL-123")
    with caplog.at_level(logging.INFO, logger="calsnap-proxy"):
        res = post_photo(client)
    assert res.status_code == 502
    assert "SECRET-DETAIL-123" not in res.get_data(as_text=True)
    assert res.get_json()["error"] == mod._MSG_GEMINI_FAILED
    assert "SECRET-DETAIL-123" in caplog.text  # 상세는 서버 로그에만


def test_rate_limited_gemini_keeps_429(server):
    _, fake, client = server()
    fake.result = ResourceExhausted("quota PROJECT-XYZ")
    res = post_photo(client)
    assert res.status_code == 429
    assert "PROJECT-XYZ" not in res.get_data(as_text=True)


def test_parse_failure_hides_raw_text_everywhere(server, caplog):
    _, fake, client = server()
    fake.result = "모델이 이상한 말을 함 RAW-FOOD-TEXT"
    with caplog.at_level(logging.INFO, logger="calsnap-proxy"):
        res = post_text(client, name="비밀음식HINT")
    assert res.status_code == 502
    assert "RAW-FOOD-TEXT" not in res.get_data(as_text=True)
    assert "RAW-FOOD-TEXT" not in caplog.text
    assert "비밀음식HINT" not in caplog.text


def test_blocked_response_text_is_502_not_500(server):
    _, fake, client = server()
    fake.response_text = ValueError("blocked by safety filter DETAIL")
    res = post_photo(client)
    assert res.status_code == 502
    assert "DETAIL" not in res.get_data(as_text=True)


def test_logs_never_contain_image_or_hint(server, caplog):
    _, fake, client = server()
    img = jpeg()
    b64 = base64.b64encode(img).decode()
    with caplog.at_level(logging.DEBUG):
        client.post("/recognize", json={"image": b64, "hint": "HINT-PRIVATE"}, headers=headers())
        fake.result = InternalServerError("x")
        client.post("/recognize", json={"image": base64.b64encode(jpeg()).decode(), "hint": "HINT-PRIVATE"},
                    headers=headers())
    assert b64[:40] not in caplog.text
    assert "HINT-PRIVATE" not in caplog.text
    assert "203.0.113.10" not in caplog.text


# ── 카운터 저장소 장애 ─────────────────────────────────────────────────────

class _BrokenStore:
    def try_acquire(self, *a):
        raise RuntimeError("db down")

    def refund(self, *a):
        raise RuntimeError("db down")

    def get_counts(self, *a):
        raise RuntimeError("db down")


def test_usage_store_error_fails_closed(server, monkeypatch):
    mod, fake, client = server()
    monkeypatch.setattr(mod, "_usage_store", _BrokenStore())
    res = post_photo(client)
    assert res.status_code == 503
    assert "db down" not in res.get_data(as_text=True)
    assert post_text(client).status_code == 503
    assert fake.calls == []


def test_store_error_on_global_rolls_back_device_and_ip(server, monkeypatch):
    mod, fake, client = server()
    real = mod._usage_store

    class GlobalBroken:
        def try_acquire(self, key, day, kind, limit):
            if key == mod._GLOBAL_CLIENT_KEY:
                raise RuntimeError("db down")
            return real.try_acquire(key, day, kind, limit)

        def refund(self, *a):
            return real.refund(*a)

        def get_counts(self, *a):
            return real.get_counts(*a)

    monkeypatch.setattr(mod, "_usage_store", GlobalBroken())
    assert post_photo(client).status_code == 503
    assert client.get("/usage", headers=headers()).get_json()["usage"]["photo"]["used"] == 0
    assert mod._ip_usage_store.get_counts(mod._hash_key("ip:203.0.113.10"), mod._today_kst()) == {"photo": 0}
    assert fake.calls == []


# ── 입력 검증 ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("amount", [True, "1", 0, -1])
def test_text_amount_validation(server, amount):
    _, fake, client = server()
    res = client.post("/recognize-text", json={"foodName": "x", "amount": amount, "unit": "g"},
                      headers=headers())
    assert res.status_code == 400
    assert fake.calls == []


def test_text_amount_infinity_rejected(server):
    _, fake, client = server()
    res = client.post("/recognize-text", data='{"foodName": "x", "amount": Infinity, "unit": "g"}',
                      content_type="application/json", headers=headers())
    assert res.status_code == 400
    assert fake.calls == []


def test_non_object_json_body_is_400(server):
    _, _, client = server()
    assert client.post("/recognize", json=["image"], headers=headers()).status_code == 400
    assert client.post("/recognize-text", json=["x"], headers=headers()).status_code == 400
