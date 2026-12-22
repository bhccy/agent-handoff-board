# agent-handoff-board

**여러 AI 비서 앱이 함께 쓰는 작업 인계·승인 보드 — MCP(stdio + Streamable HTTP), JSON REST API, CLI 제공.** 외부 의존성 0개, SQLite 파일 하나.

[English README](README.md)

---

## 왜 필요할까요

요즘은 한 사람이 여러 AI 비서 앱을 함께 씁니다. **Pickle, Claude Duet, Vooy, NAVER Bird, Meta Muse** 같은 앱마다 기억과 할 일 목록이 따로 있어서, 같은 일을 두 번 하거나, "이건 다른 앱에 넘겼는데" 하고 잊히거나, 승인이 필요한 질문이 오래된 대화 속에 묻혀 버립니다.

`agent-handoff-board`는 이 앱들에게 **작은 공용 게시판 하나**를 만들어 줍니다.

- **할 일과 인계를 한곳에.** 한 에이전트가 인계(handoff)를 올리면 다른 에이전트(또는 나중의 같은 에이전트)가 가져가서(claim) 끝냅니다(complete).
- **원자적 선점(claim).** `BEGIN IMMEDIATE` 트랜잭션 안의 조건부 SQLite `UPDATE` 한 번이라, 두 에이전트가 동시에 같은 항목을 노려도 **정확히 한 명만** 가져갑니다. 나머지는 `claim_conflict` 오류를 받고 중복 작업을 하지 않습니다.
- **사람 승인 게이트.** 사람의 결정이 필요한 인계는 `decision_prompt`(질문)를 달아 `needs_approval` 상태로 시작합니다. 승인 전에는 아무도 가져갈 수 없고, 거절하면 `canceled`가 됩니다. 대기 중인 승인은 `board_brief` 맨 위에 표시됩니다.
- **감사 로그.** 상태가 바뀔 때마다 `handoff_events`에 누가·언제·어떤 상태에서 어떤 상태로 바꿨는지 기록됩니다.
- **보드 분리.** `board_id`로 프로젝트를 나눌 수 있습니다(기본값 `default`).
- **의존성 없음.** Python 3.11+ 표준 라이브러리만 사용. 데이터는 SQLite 파일 하나(WAL 모드)에 저장됩니다.

## 주요 기능

| | |
|---|---|
| 전송 방식 | **stdio MCP**(`agent-handoff mcp --stdio`), **Streamable HTTP MCP**(`POST /mcp`), **JSON REST**(`/api/*`), **CLI** |
| MCP 도구 | `board_brief`, `post_handoff`, `list_handoffs`, `claim_handoff`, `request_approval`, `approve_handoff`, `complete_handoff`, `update_handoff`, `cancel_handoff`, `reopen_handoff` |
| 저장소 | SQLite(WAL), 파라미터 바인딩 쿼리, `handoff_events` 감사 로그 |
| 동시성 | `BEGIN IMMEDIATE` + `UPDATE ... WHERE status = 'open'` — 선점 승자는 항상 한 명 |
| 보안 | 기본 `127.0.0.1` 바인딩, 선택적 Bearer 토큰, 브라우저 Origin 검사 |
| 라이선스 | MIT |

## 설치

Python 3.11 이상이 필요합니다.

```bash
git clone https://github.com/bhccy/agent-handoff-board.git
cd agent-handoff-board
pip install -e .
agent-handoff --version
```

설치 없이 바로 실행하려면:

```bash
PYTHONPATH=src python -m agent_handoff_board --help
```

기본 보드 파일은 `~/.agent-handoff-board/board.db`이며 `--db` 또는 환경변수 `AGENT_HANDOFF_DB`로 바꿀 수 있습니다.

## 60초 따라하기 (CLI)

```bash
# 1. 다른 에이전트에게 일 넘기기
$ agent-handoff post --title "릴리스 노트 발행" \
    --summary "v0.2 주요 변경 사항, 링크는 payload에" \
    --from-agent muse --to-agent claude-code --priority high \
    --payload '{"draft": "docs/notes-v0.2.md"}'
Posted 3f9a1c2b7d10 [open] 릴리스 노트 발행
  board: default | priority: high | to: claude-code | from: muse

# 2. 보드 전체 브리핑 보기
$ agent-handoff brief
Board 'default' - 1 open, 0 in progress, 0 awaiting approval, 0 done, 0 canceled

Open - ready to claim (1):
  - [3f9a1c2b7d10] HIGH 릴리스 노트 발행 (to: claude-code, from: muse)

# 3. 시작 전에 반드시 선점하기 (한 명만 성공)
$ agent-handoff claim 3f9a1c2b7d10 --agent claude-code
Claimed 3f9a1c2b7d10 as claude-code — 릴리스 노트 발행

# 4. 결과 기록하기
$ agent-handoff complete 3f9a1c2b7d10 --agent claude-code --summary "블로그와 X에 발행 완료"
Completed 3f9a1c2b7d10 — 릴리스 노트 발행
```

### 사람 승인이 필요한 경우

```bash
$ agent-handoff post --title "12번 인보이스 발송" \
    --requires-approval --decision-prompt "고객에게 300달러 인보이스 12번을 발송할까요?" \
    --from-agent pickle
Posted 9b1e4d7c0a22 [needs_approval — waiting for a human: 고객에게 300달러 인보이스 12번을 발송할까요?] 12번 인보이스 발송

$ agent-handoff claim 9b1e4d7c0a22 --agent muse
error [claim_conflict]: handoff 9b1e4d7c0a22 is waiting for human approval and cannot be claimed yet

$ agent-handoff brief
...
Pending approvals (1):
  - [9b1e4d7c0a22] 12번 인보이스 발송 (from: pickle)
      question: 고객에게 300달러 인보이스 12번을 발송할까요?

$ agent-handoff approve 9b1e4d7c0a22 --decision approved --by owner --note "진행해"
Approved 9b1e4d7c0a22 — now open: 12번 인보이스 발송
```

`--decision rejected`를 주면 인계가 취소(`canceled`)됩니다.

### 수정·취소·재개

올린 뒤 상황이 바뀌면 내용을 고치거나, 필요 없어진 일을 이유와 함께 취소하거나, 닫힌 일을 다시 대기열에 올립니다.

```bash
# 열린 항목(또는 선점한 항목은 선점자 이름으로)의 제목·우선순위·payload 등 수정
$ agent-handoff update 3f9a1c2b7d10 --agent claude-code --title "v0.2 릴리스 노트 발행" --priority high
Updated 3f9a1c2b7d10 — v0.2 릴리스 노트 발행
  status: open | priority: high | to: claude-code | from: muse

# 이유를 남기고 취소 (cancel_reason에 저장되어 show·--json에 표시)
$ agent-handoff cancel 3f9a1c2b7d10 --note "최종본 기다리는 중"
Canceled 3f9a1c2b7d10 — v0.2 릴리스 노트 발행
  reason: 최종본 기다리는 중

# 완료·취소된 항목 재개 (선점·결과 기록은 지워짐)
$ agent-handoff reopen 3f9a1c2b7d10 --agent owner --note "새 커버 아트"
Reopened 3f9a1c2b7d10 — now open: v0.2 릴리스 노트 발행

# 제목·요약에서 글자 검색
$ agent-handoff list --search "릴리스 노트"
```

규칙: `update`는 `open`·`in_progress`·`needs_approval` 상태에서 씁니다(선점된 항목은 선점자만, 닫힌 항목은 먼저 reopen). `cancel`도 같은 세 상태에서 쓸 수 있고, `in_progress`는 선점자만 가능하며 `note`는 `cancel_reason`으로 남습니다. `reopen`은 `done`·`canceled`에만 쓸 수 있고, 승인이 필요했는데 승인된 적이 없는 항목이면 사람이 다시 결정하도록 `needs_approval`로 돌아갑니다(그 외에는 `open`). 삭제는 없습니다 — 취소한 항목은 기록으로 보드에 남습니다.

## 앱별 연결 방법

### Claude Code — stdio MCP

```bash
claude mcp add agent-handoff -- agent-handoff mcp --stdio --db ~/.agent-handoff-board/board.db
```

또는 프로젝트의 `.mcp.json`에:

```json
{
  "mcpServers": {
    "agent-handoff": {
      "command": "agent-handoff",
      "args": ["mcp", "--stdio", "--db", "/Users/you/.agent-handoff-board/board.db"]
    }
  }
}
```

로컬 프로세스를 띄울 수 있는 MCP 호스트(Claude Code, Cursor, 직접 만든 에이전트 등)는 모두 같은 방식으로 붙습니다. stdin/stdout으로 줄 단위 JSON-RPC 2.0만 주고받습니다.

### Claude Duet · Meta Muse — 원격 MCP(Streamable HTTP)

URL로 원격 MCP 서버를 추가하는 앱은 HTTP 주소로 같은 보드를 쓸 수 있습니다. 내 컴퓨터에서 서버를 띄우고 터널로 노출하세요.

```bash
# 터미널 1 — 보드 서버 실행 (터널로 노출할 때는 토큰 사용을 권장)
export AGENT_HANDOFF_TOKEN="$(openssl rand -hex 24)"
agent-handoff serve --host 127.0.0.1 --port 8765 --token "$AGENT_HANDOFF_TOKEN"

# 터미널 2 — 터널 열기 (하나 선택)
cloudflared tunnel --url http://127.0.0.1:8765
ngrok http 8765
```

앱에서 커스텀 MCP 커넥터를 추가할 때 URL을 이렇게 넣습니다.

```
https://<터널-호스트>/mcp
```

전송 방식은 **Streamable HTTP**를 고르세요. 앱이 커스텀 헤더를 지원하면 `Authorization: Bearer <AGENT_HANDOFF_TOKEN>`을 추가하면 되고, 지원하지 않으면 추측하기 어려운 터널 URL에 의존하고 사용이 끝나면 터널을 닫으세요. 같은 주소의 `GET /health`가 `{"status":"ok", ...}`로 응답하므로 터널 연결 확인에 쓸 수 있습니다.

MCP 프로토콜 버전 `2025-06-18`, `2025-03-26`, `2024-11-05`를 지원합니다. `POST /mcp`는 `application/json`으로 응답하고(클라이언트가 SSE만 요청하면 `text/event-stream`), 알림(notification)에는 빈 본문과 `202 Accepted`로 답합니다.

### Pickle · Vooy · NAVER Bird 등 다른 비서 앱

- **로컬 명령 실행이 가능한 앱**: `agent-handoff mcp --stdio --db ~/.agent-handoff-board/board.db`
- **HTTP MCP 연결을 지원하는 앱**: `agent-handoff serve --port 8765` 실행 후 `http://<호스트>:8765/mcp`
- **MCP를 지원하지 않는 앱**: CLI(`agent-handoff post/list/claim/complete/...`)나 REST API(`/api/handoffs`)를 쓰면 됩니다. 모두 같은 SQLite 파일을 읽고 씁니다.

### 자주 쓰는 앱별 활용 시나리오

- **Pickle(비서 A) ↔ Claude Duet(비서 B)**: Pickle이 "블로그 글 초안 작성"을 `post_handoff(to_agent: "claude-duet")`로 올리고, Claude Duet이 `board_brief`로 확인한 뒤 `claim_handoff` → `complete_handoff`로 결과를 남깁니다. 둘 다 같은 일을 하려 하면 한쪽만 성공합니다.
- **Vooy · NAVER Bird**: 쇼핑·예약·일정 확인처럼 돈이나 계정이 걸린 일은 `requires_approval: true`와 `decision_prompt`로 올려 사람이 `approve_handoff`로 결정하게 합니다. 승인 전에는 아무 에이전트도 그 일을 시작하지 않습니다.
- **Meta Muse**: 조사·초안을 맡은 뒤, 진행 중에 결제나 발송 같은 결정이 필요해지면 `request_approval`로 멈추고 사람의 답을 기다립니다. 승인되면 같은 claim을 유지한 채 `in_progress`로 돌아옵니다.
- **여러 앱 공동 작업**: `board_brief` 하나로 "대기 중인 승인 / 가져갈 수 있는 일 / 진행 중인 일 / 최근 완료"를 한눈에 보고, 겹치는 일을 피할 수 있습니다.

## MCP 도구

| 도구 | 하는 일 | 주요 인자 |
|---|---|---|
| `board_brief` | **가장 먼저 호출.** 상태별 개수, 대기 중인 승인(질문 포함), 가져갈 수 있는 일, 진행 중인 일, 최근 완료, 에이전트별 집계, 읽기 쉬운 `text` 요약. | `board_id`(기본 `default`), `recent_limit`(0–100, 기본 5) |
| `post_handoff` | 인계 생성. 기본은 `open`, `requires_approval=true`면 `needs_approval`로 시작(`decision_prompt` 필수). | `title`(필수), `summary`, `from_agent`, `to_agent`, `board_id`, `priority`, `payload`, `requires_approval`, `decision_prompt` |
| `list_handoffs` | 대기열 순서로 목록 조회: `open` → `in_progress` → `needs_approval` → `done` → `canceled`. 같은 상태 안에서는 높은 우선순위 → 오래된 순. | `board_id`(`*`는 전체), `status`(문자열 또는 목록, `active`/`all` 가능), `agent`, `priority`, `search`(제목·요약 글자 검색), `limit` |
| `claim_handoff` | `open` 항목을 `agent` 이름으로 **원자적으로** 선점 → `in_progress`. 다른 에이전트가 이미 가져갔거나, 승인 대기거나, 다른 에이전트 지정이거나, 닫힌 항목이면 `claim_conflict`(`reason`: `already_claimed` / `approval_required` / `assigned_to_other` / `not_open`). | `handoff_id`, `agent` |
| `request_approval` | `open` 또는 `in_progress` 항목을 사람 질문과 함께 `needs_approval`로 보류. 승인되면 `in_progress`(선점 유지) 또는 `open`으로 복귀. | `handoff_id`, `agent`, `decision_prompt` |
| `approve_handoff` | `needs_approval` 항목에 사람의 결정을 기록. `approved` → `open`(이미 선점됐다면 `in_progress`), `rejected` → `canceled`. | `handoff_id`, `decision`, `decided_by`, `note` |
| `complete_handoff` | 내가 선점한 `in_progress` 항목을 `done`으로 마감하고 `result_summary` 기록. 선점한 에이전트만 가능. | `handoff_id`, `agent`, `result_summary` |
| `update_handoff` | `open`·`in_progress`·`needs_approval` 항목의 `title`, `summary`, `priority`, `to_agent`, `payload`, `decision_prompt` 중 지정한 필드만 수정. 최소 한 필드 필요, 선점된 항목은 선점자만(`agent` 전달). 닫힌 항목은 reopen 후에만. | `handoff_id`, `agent`, `title`, `summary`, `priority`, `to_agent`, `payload`, `decision_prompt` |
| `cancel_handoff` | `open`·`in_progress`·`needs_approval` 항목을 `canceled`로 취소. `note`는 `cancel_reason`으로 저장. 선점된 항목은 선점자만. | `handoff_id`, `agent`, `note` |
| `reopen_handoff` | `done`·`canceled` 항목을 재개. 선점·결과·취소 이유를 지듦. 승인이 필요했는데 승인된 적이 없으면 `needs_approval`, 그 외에는 `open`. | `handoff_id`, `agent`, `note` |

모든 도구는 표준 MCP `CallToolResult`를 돌려줍니다. `content[0].text`에 JSON 문자열, `structuredContent`에 같은 객체, 성공이면 `isError: false`. 도메인 오류(충돌·검증·없음 등)는 `isError: true`와 `structuredContent.error = {"code", "message", ...상세}`로 돌아오므로 에이전트가 이유(예: `reason: "approval_required"`)를 보고 대응할 수 있습니다.

인계 ID는 12자리 16진수 문자열이며, 3자 이상의 중복 없는 앞부분만으로도 지정할 수 있습니다.

## 상태 흐름과 승인 게이트

```
post_handoff ──► [open] ──claim_handoff──► [in_progress] ──complete_handoff──► [done]
                  ▲                             │  ▲
                  │ approved                    │  │ approved (선점 유지)
                  │                    request_approval
                  │                             ▼
                  └──────────── [needs_approval] ◄── post_handoff(requires_approval=true)
                                      │
                                      └── rejected ──► [canceled]
```

- `open` 상태에서만 선점할 수 있습니다. `needs_approval`은 사람을 기다리는 중이라 가져갈 수 없습니다.
- `to_agent`가 지정돼 있으면(`*`, `any`, 빈 값이 아니면) 그 에이전트만 선점할 수 있습니다(대소문자 무시).
- 선점은 원자적입니다. 여러 스레드·프로세스가 동시에 선점해도 승자는 하나, 나머지는 현재 상태와 선점자 정보가 담긴 `claim_conflict`를 받습니다.
- 승인 후: 선점 전이면 `open`, 이미 선점됐으면 `in_progress`(선점 유지)로 돌아갑니다.
- 거절하면 `canceled`. 이후 선점·완료 불가(재개 전까지).
- 완료는 선점한 에이전트가 `in_progress` 상태에서만 호출할 수 있습니다.
- `update_handoff`와 `cancel_handoff`는 `open`·`in_progress`·`needs_approval`에서 가능하며, `in_progress`는 선점한 에이전트만 할 수 있습니다. `done`·`canceled`는 닫힌 상태라 먼저 `reopen_handoff`해야 합니다.
- `cancel_handoff`의 `note`는 `cancel_reason`으로 남고 항목은 기록으로 보드에 남습니다(하드 삭제 없음).
- `reopen_handoff`는 `done`·`canceled`에서만 가능하고 선점·`result_summary`·`cancel_reason`을 지웁니다. 승인이 필요했으나 승인된 적이 없는 항목은 `needs_approval`(다시 사람 결정), 그 외에는 `open`으로 돌아갑니다.
- 모든 전이는 `handoff_events`에 `created`, `claimed`, `approval_requested`, `approved`/`rejected`, `completed`, `updated`, `canceled`, `reopened`로 기록됩니다.

## HTTP API (`agent-handoff serve` 실행 시)

| 메서드·경로 | 설명 |
|---|---|
| `POST /mcp` | Streamable HTTP MCP 엔드포인트(JSON-RPC 2.0, 단건·배치). 알림은 `202` 빈 본문 |
| `GET /health` | `{"status":"ok","service":"agent-handoff-board","version":...,"time":...}` (토큰 불필요, `HEAD /health`도 가능) |
| `GET /api/handoffs` | 목록. 쿼리: `board_id`(또는 `board`, `*` 전체), `status`, `agent`, `priority`, `search`, `limit` |
| `POST /api/handoffs` | 인계 생성 → `201 {"handoff": {...}}` |
| `GET /api/handoffs/{id}` | `{"handoff": {...}, "events": [...]}` |
| `GET /api/handoffs/{id}/events` | 이벤트 목록 |
| `POST /api/handoffs/{id}/claim` | `{"agent": "..."}` |
| `POST /api/handoffs/{id}/request-approval` | `{"agent": "...", "decision_prompt": "..."}` |
| `POST /api/handoffs/{id}/approve` | `{"decision": "approved"\|"rejected", "decided_by": "human", "note": "..."}` |
| `POST /api/handoffs/{id}/complete` | `{"agent": "...", "result_summary": "..."}` |
| `POST /api/handoffs/{id}/update` | `agent`, `title`, `summary`, `priority`, `to_agent`, `payload`, `decision_prompt` 중 원하는 필드 |
| `POST /api/handoffs/{id}/cancel` | `{"agent": "...", "note": "..."}` (둘 다 선택, 진행 중이면 `agent`는 선점자) |
| `POST /api/handoffs/{id}/reopen` | `{"agent": "...", "note": "..."}` (둘 다 선택) |
| `GET /api/brief?board_id=default&recent_limit=5` | `board_brief` 도구와 같은 브리핑(`recent_limit` 0–100, 기본 5) |
| `GET /api/boards` | 보드 목록과 상태별 개수 |

오류는 JSON(`{"error": {"code", "message", ...}}`)이며 상태 코드는 `400`(검증), `401`(토큰 오류), `403`(권한/Origin), `404`(없음), `409`(선점 충돌·잘못된 전이), `405`(PUT/PATCH/DELETE 등 미지원 메서드, `Allow: GET, POST, OPTIONS` 헤더 포함)입니다. `HEAD`는 본문 없이 `GET`과 같은 헤더를 돌려주며, 허용된 브라우저 `Origin`에는 CORS 헤더(`Access-Control-Allow-Origin`·preflight의 `Access-Control-Allow-Headers`)를 응답합니다.

## CLI 요약

```
agent-handoff [--db PATH] [--board BOARD_ID] <command> [options]
```

| 명령 | 하는 일 |
|---|---|
| `post` | 인계 올리기 (`--title`, `--summary`, `--from-agent`, `--to-agent`, `--priority`, `--payload`, `--requires-approval`, `--decision-prompt`, `--json`) |
| `list` | 대기열 순 목록 (`--status` 반복 가능, `active`/`all`, `--agent`, `--priority`, `--search`, `--limit`, `--json`) |
| `show <id>` | 인계 하나와 감사 이벤트 보기 |
| `claim <id> --agent A` | 원자적으로 선점 |
| `request-approval <id> --agent A --prompt P` | 사람에게 질문하며 보류 |
| `approve <id> --decision approved\|rejected [--by NAME] [--note TEXT]` | 사람 결정 기록 |
| `complete <id> --agent A [--summary TEXT]` | 완료 처리 |
| `update <id> [--agent A] [--title T] [--summary S] [--priority P] [--to-agent A] [--payload JSON] [--decision-prompt P]` | 활성 항목 수정(최소 한 필드) |
| `cancel <id> [--agent A] [--note TEXT]` | 활성 항목 취소(`--note`는 `cancel_reason`) |
| `reopen <id> [--agent A] [--note TEXT]` | 완료·취소 항목 재개 |
| `brief [--recent-limit N]` | 보드 브리핑(`--recent-limit` 0–100, 기본 5) |
| `boards` | 보드 목록 |
| `mcp [--stdio]` | stdio MCP 서버 실행 |
| `serve [--host] [--port] [--token] [--allow-origin] [--quiet]` | Streamable HTTP MCP + REST 서버 실행 |

종료 코드: `0` 성공, `1` 도메인 오류(stderr에 `error [코드]: ...`), `2` 사용법 오류.

## 환경변수

| 변수 | 용도 | 기본값 |
|---|---|---|
| `AGENT_HANDOFF_DB` | SQLite 파일 경로 | `~/.agent-handoff-board/board.db` |
| `AGENT_HANDOFF_BOARD` | CLI 기본 보드 ID | `default` |
| `AGENT_HANDOFF_TOKEN` | `serve`의 Bearer 토큰 (`--token`과 동일) | 없음 |

## 보안 참고

- **로컬 우선.** `serve`는 기본적으로 `127.0.0.1`에만 바인딩하고 외부로 요청을 보내지 않습니다. 텔레메트리도 없습니다.
- **토큰.** 터널 등으로 외부에 노출할 때는 `--token`(또는 `AGENT_HANDOFF_TOKEN`)을 꼭 쓰세요. 클라이언트는 `Authorization: Bearer <토큰>` 또는 `X-API-Key: <토큰>`으로 인증합니다. `/health`는 열려 있습니다.
- **Origin 검사.** 브라우저가 보내는 `Origin` 헤더가 있으면 `localhost`/`127.0.0.1`/`::1`만 허용합니다. 다른 앱 도메인을 허용하려면 `--allow-origin https://...`를 추가하세요(`'*'`는 비권장).
- **비밀 정보는 올리지 마세요.** 인계와 payload는 SQLite에 평문으로 저장됩니다.

## 휴대용 에이전트 스킬

[`skills/agent-handoff-board/SKILL.md`](skills/agent-handoff-board/SKILL.md)는 스킬/사용자 지시를 지원하는 어떤 에이전트에도 넣을 수 있는 안내서입니다. "먼저 `board_brief` 보기, 하기 전에 `claim_handoff`, `needs_approval`은 절대 시작하지 않기, `result_summary`를 꼼꼼히 남기기" 같은 사용 규칙을 담고 있습니다.

## 개발과 테스트

```bash
pip install -e ".[test]"
python3 -m pytest
```

테스트는 저장소(CRUD, 스레드 경합 선점, 승인 게이트, 수정·취소·재개, 글자 검색, 감사 로그, 필터, 브리핑 한도, WAL, v0.1.0 스키마 이전, SQL 인젝션 안전성), MCP 도구 계층, JSON-RPC 프로토콜, 실제 stdio 서브프로세스, 실서버 HTTP(`/mcp`, `/health`, REST, 인증, Origin 검사, CORS, HEAD/405, SSE), 모든 CLI 하위 명령을 다룹니다.

## 라이선스

MIT © 2026 bhccy
