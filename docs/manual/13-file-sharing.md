# 13. 파일 공유

## 개요

두 가지 방향의 파일 공유를 지원:
1. **유저 → 봇**: 웹 UI에서 파일 첨부하여 메시지 전송
2. **봇 → 유저**: 로컬 파일을 웹 링크로 변환하여 공유

## 유저 → 봇: 파일 첨부

### 업로드 프로세스

```
1. 파일 선택 (버튼, 드래그, Ctrl+V)
2. POST /api/files/upload (JSON 모드)
   → Supabase Storage signed URL 발급 (2분 유효)
3. PUT signed URL (파일 직접 업로드)
   → Vercel 4.5MB 제한 우회
4. 메시지에 파일 메타데이터 포함
   → { name, url, size, type }
```

### 제한

- 최대 파일 크기: **50MB**
- 지원 형식: 모든 파일 (이미지, PDF, 문서 등)

### 데몬 처리

```
데몬이 메시지 폴링 → 파일 URL 감지
  ↓ Supabase Storage에서 다운로드
  ↓ ~/.claude-daemon/downloads/ 에 저장
  ↓ 로컬 경로를 Claude Code에 전달
```

### 스토리지 정리

데몬이 파일을 다운로드한 후 Supabase Storage에서 삭제 (스토리지 절약).

## 봇 → 유저: 파일 공유

### 업로드 API

```
POST $API_URL/api/files/upload
인증: Authorization: Bearer $API_KEY
Content-Type: multipart/form-data
Body: file (FormData)

응답:
{
  "url": "https://xxx.supabase.co/storage/v1/object/public/...",
  "name": "report.pdf",
  "size": 123456,
  "type": "application/pdf"
}
```

### 사용 방법 (봇)

`_common` 프롬프트에 정의:

```bash
API_URL=$(python3 -c "import json; c=json.load(open('/Users/sean/.claude-daemon/config.json')); print(c.get('api_url'))")
API_KEY=$(python3 -c "import json; print(json.load(open('/Users/sean/.claude-daemon/config.json'))['api_key'])")

curl -X POST "$API_URL/api/files/upload" \
  -H "Authorization: Bearer $API_KEY" \
  -F "file=@/path/to/local/file.pdf"
```

→ 반환된 URL을 유저에게 텍스트로 전달

### 사진의 촬영 위치는 지우고 올린다 (2026-12-14)

공개 주소로 나가는 링크라서, 이 경로(FormData 업로드)로 올리는 **JPEG · HEIC 사진의 촬영 위치(GPS)는 서버가 지우고 저장한다.**
- 지우는 것은 위치 묶음뿐이다(EXIF 의 GPS 묶음 · XMP 의 GPS 항목). 다시 압축하지 않으므로 화질 · 파일 크기 · 방향 · 촬영 시각 · 기종 정보는 그대로다.
- 지웠으면 응답에 `"location_removed": true` 가 붙는다 → 유저에게 「위치 정보는 지우고 올렸습니다」라고 한 줄 알린다.
- 위치를 남겨야 하면(현장 사진 납품 등 유저가 원할 때만) 폼에 `-F "keep_location=1"` 을 더한다.
- 대상이 아닌 것: 채팅 첨부(브라우저가 직접 올리는 길 — 에이전트가 원본을 받아야 한다) · PNG · WebP · 영상 · 이미 올라와 있던 파일.
- 메타데이터가 깨져 읽을 수 없는 사진은 손대지 않고 그대로 올린다(`location_removed` 없음).

### 제한

- 최대 50MB
- 공개 URL로 생성됨 (인증 불필요)

## 미디어 업로드

오디오 파일 전용 업로드 (TTS 등):

```
POST /api/media/upload
인증: API 키
Content-Type: multipart/form-data
Body: file (audio/mpeg 등)
→ tts-audio 버킷에 저장
```

## 파일 표시 (MessageBubble)

### 이미지 파일

인라인 프리뷰 (최대 높이 240px), 클릭으로 원본 보기

### 일반 파일

```
📎 report.pdf (1.2MB)
```

클릭하면 새 탭에서 다운로드

### 자동 오픈 URL

봇이 `[[url:https://...]]` 패턴으로 보내면 자동 브라우저 오픈 + 초록 버튼 표시
