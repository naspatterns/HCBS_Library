# 외부 접속 설정 (본문 검색)

본문 검색 서버는 관리자 Mac에서 돌고, 동료와 핸드폰은 터널을 거쳐 접속한다.
**누가 쓸 수 있는지는 Google 로그인으로 가린다**: Drive 도서관 폴더를 공유받은 계정만 본문 검색이 되고, 자료 열람·다운로드는 결과의 Drive 링크로 한다(권한은 Drive가 직접 검사).

```
핸드폰·동료 브라우저 ── GitHub Pages (화면, 메타데이터 검색: 로그인 불필요)
        │  Google 로그인 토큰
        ▼
   터널(HTTPS) ── Mac 127.0.0.1:8765  검색 서버 ── data/search.sqlite
```

> 아래 2~5번은 코드 쪽 준비(서버 인증, 화면 로그인 버튼)만 끝난 상태다. 실제 Google 클라이언트 ID와 터널로는 아직 한 번도 돌려 보지 않았으므로, 처음 설정할 때 단계마다 확인하며 진행한다.

## 1. 허용 계정 목록

```bash
cp server/allowed_emails.example.txt server/allowed_emails.txt
```

Drive의 `호불연도서관[HCBS_LIBRARY]` 폴더를 공유한 사람과 같은 Google 계정을 한 줄에 하나씩 적는다 (폴더 우클릭 → 공유에서 목록 확인). 저장하면 재시작 없이 반영된다. **Drive 공유를 추가·해제할 때 이 파일도 같이 고쳐야 한다** (자동으로 따라가지 않는다).

## 2. Google OAuth 클라이언트 ID

1. <https://console.cloud.google.com/> → 프로젝트 생성 → **API 및 서비스 → OAuth 동의 화면** 구성 (외부, 앱 이름과 연락처만 입력. 요청 범위는 추가하지 않는다).
2. **사용자 인증 정보 → 사용자 인증 정보 만들기 → OAuth 클라이언트 ID → 웹 애플리케이션**.
3. **승인된 JavaScript 원본**에 `https://naspatterns.github.io` 를 넣는다 (로컬 시험도 하려면 `http://localhost:8000` 추가).
4. 발급된 클라이언트 ID(`….apps.googleusercontent.com`)를 3번에서 쓴다. 비밀값이 아니므로 클라이언트 보안 비밀은 필요 없다.

## 3. 검색 서버 자동 시작

`deploy/com.hcbs.search.plist` 안의 `__PROJECT_DIR__`, `__GOOGLE_CLIENT_ID__` 를 바꾼 뒤:

```bash
cp deploy/com.hcbs.search.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.hcbs.search.plist
curl http://127.0.0.1:8765/api/health     # {"ok":true,"auth":"google","client_id":"…"}
curl -i "http://127.0.0.1:8765/api/search?q=test"   # 401 이어야 정상
```

수동 실행: `HCBS_GOOGLE_CLIENT_ID=… python -m uvicorn server.search_server:app --host 127.0.0.1 --port 8765`

클라이언트 ID나 허용 목록이 비어 있으면 서버는 검색을 열어 주지 않고 503을 낸다. `HCBS_AUTH=off`는 인증을 끄므로 **터널을 켠 상태에서는 절대 쓰지 않는다** (터널로 들어온 요청도 서버에는 로컬 요청으로 보인다).

## 4. 터널 (고정 HTTPS 주소)

둘 중 하나.

- **Tailscale Funnel** — 자기 도메인이 없을 때. `https://<기기명>.<tailnet>.ts.net` 주소가 고정으로 나온다.
  ```bash
  brew install tailscale        # 또는 App Store의 Tailscale
  tailscale funnel --bg 8765
  tailscale funnel status
  ```
- **Cloudflare Tunnel** — Cloudflare에 연결한 자기 도메인이 있을 때.
  ```bash
  brew install cloudflared
  cloudflared tunnel login
  cloudflared tunnel create hcbs-library
  cloudflared tunnel route dns hcbs-library search.<내도메인>
  # ~/.cloudflared/config.yml 의 ingress에 http://localhost:8765 지정 후
  sudo cloudflared service install
  ```

밖에서 `curl https://<터널주소>/api/health` 가 응답하면 된다.

## 5. 화면에 서버 주소 알려 주기

`web/config.js` 의 `searchApi` 에 터널 주소를 넣고 커밋·푸시한다.

```js
window.HCBS_CONFIG = { searchApi: "https://<터널주소>" };
```

서버의 CORS 허용 출처는 `https://naspatterns.github.io` 로 고정돼 있다 (`server/search_server.py`의 `ALLOWED_ORIGINS`). 사이트 주소가 다르면 거기도 고친다.

## 6. Mac이 잠들지 않게

```bash
sudo pmset -c sleep 0
sudo pmset -c displaysleep 30
```

## 확인

- 핸드폰에서 사이트 → **본문 검색** 탭 → Google 로그인 → 검색 결과와 스니펫이 나온다.
- 허용 목록에 없는 계정으로 로그인하면 "열람 권한이 없습니다"가 나온다.
- 결과의 **Drive에서 열기**는 Drive 권한이 있는 계정에서만 열린다.

## 알아 둘 것

- 메타데이터 검색(제목·저자·폴더·파일명)은 `data/catalog.sqlite`가 GitHub Pages에 그대로 올라가므로 로그인 없이 누구나 볼 수 있다. 본문은 올라가지 않는다.
- 로그인 토큰은 1시간짜리이고 브라우저 메모리에만 둔다. 페이지를 새로 열면 다시 로그인한다(이미 로그인한 Google 계정이면 한 번 누르는 정도).
