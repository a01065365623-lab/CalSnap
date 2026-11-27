# CalSnap Gemini Proxy

Gemini API 키를 서버에만 보관하고, 클라이언트(CalSnap Flutter 앱)는 이 프록시만 호출하도록 하는 백엔드.

## API

### `POST /recognize`

요청 헤더
```
Content-Type: application/json
X-API-Key: <PROXY_API_KEY와 동일한 값, PROXY_API_KEY 설정 시 필수>
X-User-Id: <선택, 앱 온보딩 때 생성된 임의 UUID. 일일 제한 집계용(없으면 IP로 집계)>
```

요청 바디
```json
{
  "image": "<base64 인코딩된 이미지, data URI 접두사(data:image/jpeg;base64,...) 허용>",
  "hint": "<선택, 사용자가 미리 적어둔 음식명 힌트, 최대 100자>",
  "language": "<선택, 기기 언어 코드(예: ko, en, ja). foodName만 이 언어로 응답, 최대 10자>"
}
```

성공 응답 (200)
```json
{ "foodName": "김치찌개", "caloriesPer100g": 90, "estimatedWeightG": 400, "carbsG": 6, "proteinG": 8, "fatG": 4 }
```

내부적으로 GEMINI_MODEL(기본 gemini-3.8-flash)에 이미지와 함께
"이 사진 속 음식의 정확한 이름, 100g당 예상 칼로리(kcal), 추정 총 중량(g),
100g당 예상 탄수화물(g)/단백질(g)/지방(g)을 JSON으로만 답해줘:
{foodName, caloriesPer100g, estimatedWeightG, carbsG, proteinG, fatG}" 프롬프트를 보내고,
응답 텍스트를 그대로 파싱해서 돌려준다. carbsG/proteinG/fatG는 100g 기준 값이다.

`language`를 함께 보내면 foodName만 그 언어로 답하도록 프롬프트에 지시가 추가된다(지원하지
않는/알 수 없는 언어 코드면 영어로 폴백). caloriesPer100g 등 숫자 필드는 언어와 무관하다.
`hint`가 함께 오면 "힌트는 참고용일 뿐, 최종 응답 언어는 language를 따른다"는 지시도 추가된다.
기존에 저장된 로그의 foodName은 인식 당시 언어로 고정되며, 이후 언어를 바꿔도 소급 변경되지 않는다.

실패 응답: `{"error": "..."}` + 상태 코드
- 400 잘못된 요청(이미지 형식·크기 등) / 401 인증 실패
- 403 `code=daily_limit_exceeded` 하루 한도 초과(`scope`: `device`·`ip`·`global`, 형식은 기존 앱과 동일)
- 413 요청 본문이 너무 큼(본문을 읽기 전에 거절)
- 429 잠시 후 재시도(IP 분당 제한 `code=rate_limited` + `Retry-After`, 또는 Gemini 쿼터 소진)
- 502 Gemini 호출·응답 파싱 실패 / 503 서버 설정 오류(PROXY_API_KEY 없음)·카운터 저장소 장애 / 504 Gemini 타임아웃

오류 문구는 일반 메시지만 돌려주고, 상세 원인은 서버 로그에만 남긴다(사진·힌트·응답 원문은 로그에도 남기지 않음).

이미지는 긴 변이 `IMAGE_MAX_DIMENSION`(기본 768px, 앱 업로드 규격) 이하면 그대로, 넘으면
(구버전 앱의 1024px·원본 업로드) 서버에서 줄여서 Gemini로 보낸다. 0.1.4 이전 앱이 보내는
HEIC 원본은 바이트 상한만 적용해 그대로 넘긴다.

### `GET /health`

Railway 헬스체크용. `{"status": "ok"}` 반환.

## 로컬 실행

```bash
cd backend
python -m venv .venv && . .venv/Scripts/activate   # Windows Git Bash
pip install -r requirements.txt
cp .env.example .env   # 값 채우기
export $(cat .env | xargs)   # 또는 .env 로더 사용
python app.py
```

테스트(Gemini는 가짜 모델로 대체 — 네트워크·비용 없음):

```bash
pip install -r requirements-dev.txt
python -m pytest tests
```

## Gemini API 키 준비

1. https://aistudio.google.com/apikey 접속 후 Google 계정으로 로그인.
2. "Create API key"로 키 발급 (무료 티어로 시작 가능).
3. 발급받은 키를 `GEMINI_API_KEY` 환경변수 값으로 사용.
   (키를 코드/커밋에 직접 넣지 말 것 — `.env`는 `.gitignore`에 포함되어 있음.)

## Railway 배포

1. Railway에서 이 `backend/` 디렉터리를 루트로 새 프로젝트 생성 (Root Directory: `backend`).
2. `requirements.txt` + `Procfile`을 자동 인식해 Nixpacks로 빌드됨.
3. Variables 탭에 `GEMINI_API_KEY`, `PROXY_API_KEY` 등록.
   - 프로젝트에 **PostgreSQL 플러그인 추가** 후, 백엔드 서비스 Variables에
     `DATABASE_URL=${{Postgres.DATABASE_URL}}` 참조 변수 등록(일일 사용 횟수 카운터 저장용,
     `daily_usage` 테이블은 서버 기동 시 자동 생성). 미설정 시 메모리 카운터로 대체된다.
   - 선택: `GEMINI_MODEL`(기본 `gemini-3.8-flash`, 모델을 바꿀 때 재배포 없이 변수만 수정).
   - 선택: `DAILY_LIMIT_PHOTO`(기본 3), `DAILY_LIMIT_TEXT`(기본 20),
     `DAILY_LIMIT_PHOTO_PREMIUM`(기본 30, 구독 연결 전이라 미사용), `CACHE_MAX_ENTRIES`(기본 5000).
   - 한도는 기기(`X-User-Id`, 없으면 IP)별·KST 자정 기준. 초과 시
     `403 {"code": "daily_limit_exceeded", "error": "...", "usage": {...}}`.
   - 같은 사진(바이트 해시)·같은 음식명+양 요청은 메모리 캐시로 바로 응답하며 횟수에서 빠진다.
   - 남용 방지(전체 목록·기본값은 `app.py` 상단 docstring과 `.env.example`):
     IP당 분당 `IP_RATE_LIMIT_PER_MINUTE`(10), IP당 하루 `IP_DAILY_LIMIT_PHOTO/TEXT`(30/150, 메모리),
     서버 전체 하루 `GLOBAL_DAILY_LIMIT_PHOTO/TEXT`(1000/5000, DB). 카운터 저장소 오류 시 503으로 거절.
   - `PROXY_API_KEY`는 필수 — 없으면 인증 없이 열리지 않고 503으로 거절한다.
   - `TRUSTED_PROXY_COUNT`(기본 1): 배포 후 로그의 `forwarded_for_entries=N`이 1인지 확인.
     값이 프록시 구성과 다르면 모든 사용자가 같은 IP로 묶이거나 IP 위조가 가능해진다.
   - 모든 인식 응답과 `GET /usage`는
     `"usage": {"photo": {"used", "limit", "remaining"}, "text": {...}}`를 포함한다.
4. 배포 완료 후 발급된 URL을 Flutter 쪽 `GeminiFoodRecognitionService`의
   `proxyBaseUrl`(`lib/services/gemini_food_recognition_service.dart`)에
   `--dart-define=PROXY_BASE_URL=...`로 반영.
