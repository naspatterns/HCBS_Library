// 배포 설정 — 본문 검색 서버(server/search_server.py)의 외부 주소.
//
// 터널을 연결한 뒤 그 HTTPS 주소를 넣는다 (끝에 / 없이). 예:
//   searchApi: "https://hcbs-mac.example.ts.net"
// 비워 두면 같은 컴퓨터의 개발 서버(http://127.0.0.1:8765)를 쓴다.
//
// Google 로그인에 쓰는 클라이언트 ID는 여기 적지 않는다. 서버가
// /api/health 로 알려 준다 (서버의 HCBS_GOOGLE_CLIENT_ID 환경변수).
window.HCBS_CONFIG = {
  searchApi: "",
};
