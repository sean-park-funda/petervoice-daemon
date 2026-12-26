---
name: agent-browser
description: Browser automation CLI for AI agents. Use when the user needs to interact with websites, including navigating pages, filling forms, clicking buttons, taking screenshots, extracting data, testing web apps, or automating any browser task. Triggers include requests to "open a website", "fill out a form", "click a button", "take a screenshot", "scrape data from a page", "test this web app", "login to a site", "automate browser actions", or any task requiring programmatic web interaction.
allowed-tools: Bash(npx agent-browser:*), Bash(agent-browser:*)
pv_version: "1.5.1"
---

# Browser Automation with agent-browser

## Core Workflow

Every browser automation follows this pattern:

1. **Navigate**: `agent-browser open <url>`
2. **Snapshot**: `agent-browser snapshot -i` (get element refs like `@e1`, `@e2`)
3. **Interact**: Use refs to click, fill, select
4. **Re-snapshot**: After navigation or DOM changes, get fresh refs

```bash
agent-browser open https://example.com/form
agent-browser snapshot -i
# Output: @e1 [input type="email"], @e2 [input type="password"], @e3 [button] "Submit"

agent-browser fill @e1 "user@example.com"
agent-browser fill @e2 "password123"
agent-browser click @e3
agent-browser wait --load networkidle
agent-browser snapshot -i  # Check result
```

## Command Chaining

Commands can be chained with `&&` in a single shell invocation. The browser persists between commands via a background daemon, so chaining is safe and more efficient than separate calls.

```bash
# Chain open + wait + snapshot in one call
agent-browser open https://example.com && agent-browser wait --load networkidle && agent-browser snapshot -i

# Chain multiple interactions
agent-browser fill @e1 "user@example.com" && agent-browser fill @e2 "password123" && agent-browser click @e3

# Navigate and capture
agent-browser open https://example.com && agent-browser wait --load networkidle && agent-browser screenshot page.png
```

**When to chain:** Use `&&` when you don't need to read the output of an intermediate command before proceeding (e.g., open + wait + screenshot). Run commands separately when you need to parse the output first (e.g., snapshot to discover refs, then interact using those refs).

**긴 앞부분을 줄일 때는 변수 말고 함수로.** 맥의 Bash 도구는 zsh 라서 `AB="agent-browser --session x"; $AB open …` 은
`command not found` 로 통째로 안 돈다(변수를 낱말로 쪼개지 않는다. `| tail` · `>/dev/null` 이 붙으면 실패가 보이지도 않는다).

```bash
br(){ agent-browser --session myproj-job --restore myproj-job "$@"; }   # 공유 크롬이면 --cdp … --session … --pin-tab 을 이 안에
br open https://example.com && br snapshot -i
```

- 함수는 Bash 호출마다 새로 정의한다(호출마다 새 셸이다).
- 이름을 `ab` 로 짓지 않는다 — macOS 에 같은 이름의 명령(`/usr/sbin/ab`, ApacheBench)이 있다.
- `timeout 60 br …` 은 안 된다. 시간 제한은 함수 안에 넣는다: `br(){ timeout 60 agent-browser … "$@"; }`

## Essential Commands

```bash
# Navigation
agent-browser open <url>              # Navigate (aliases: goto, navigate)
agent-browser close                   # Close browser

# Snapshot
agent-browser snapshot -i             # Interactive elements with refs (recommended)
agent-browser snapshot -i -C          # Include cursor-interactive elements (divs with onclick, cursor:pointer)
agent-browser snapshot -s "#selector" # Scope to CSS selector

# Interaction (use @refs from snapshot)
agent-browser click @e1               # Click element
agent-browser click @e1 --new-tab     # Click and open in new tab
agent-browser fill @e2 "text"         # Clear and type text
agent-browser type @e2 "text"         # Type without clearing
agent-browser select @e1 "option"     # Select dropdown option
agent-browser check @e1               # Check checkbox
agent-browser press Enter             # Press key
agent-browser scroll down 500         # Scroll page

# Get information
agent-browser get text @e1            # Get element text
agent-browser get url                 # Get current URL
agent-browser get title               # Get page title

# Wait
agent-browser wait @e1                # Wait for element
agent-browser wait --load networkidle # Wait for network idle
agent-browser wait --url "**/page"    # Wait for URL pattern
agent-browser wait 2000               # Wait milliseconds

# Capture
agent-browser screenshot              # Screenshot to temp dir
agent-browser screenshot --full       # Full page screenshot
agent-browser screenshot --annotate   # Annotated screenshot with numbered element labels
agent-browser pdf output.pdf          # Save as PDF
```

## Common Patterns

### Form Submission

```bash
agent-browser open https://example.com/signup
agent-browser snapshot -i
agent-browser fill @e1 "Jane Doe"
agent-browser fill @e2 "jane@example.com"
agent-browser select @e3 "California"
agent-browser check @e4
agent-browser click @e5
agent-browser wait --load networkidle
```

### Authentication with State Persistence

```bash
# Login once and save state
agent-browser open https://app.example.com/login
agent-browser snapshot -i
agent-browser fill @e1 "$USERNAME"
agent-browser fill @e2 "$PASSWORD"
agent-browser click @e3
agent-browser wait --url "**/dashboard"
agent-browser state save auth.json

# Reuse in future sessions
agent-browser state load auth.json
agent-browser open https://app.example.com/dashboard
```

### Session Persistence

```bash
# Auto-save/restore cookies and localStorage across browser restarts.
# --session 은 "브라우저 인스턴스 격리", --restore 는 "쿠키 영속화 키"로 별개다.
# (--session-name 은 CLI 가 restore 키의 legacy alias 로 표기하는 옛 플래그다. 쓰지 마라.)
agent-browser --session myapp --restore myapp open https://app.example.com/login
# ... login flow ...
agent-browser --session myapp close  # State auto-saved to ~/.agent-browser/sessions/

# Next time, state is auto-loaded
agent-browser --session myapp --restore myapp open https://app.example.com/dashboard

# Encrypt state at rest
export AGENT_BROWSER_ENCRYPTION_KEY=$(openssl rand -hex 32)
agent-browser --session secure --restore secure open https://app.example.com

# Manage saved states
agent-browser state list
agent-browser state show myapp-default.json
agent-browser state clear myapp
agent-browser state clean --older-than 7
```

### Data Extraction

```bash
agent-browser open https://example.com/products
agent-browser snapshot -i
agent-browser get text @e5           # Get specific element text
agent-browser get text body > page.txt  # Get all page text

# JSON output for parsing
agent-browser snapshot -i --json
agent-browser get text @e1 --json
```

### Parallel Sessions

```bash
agent-browser --session site1 open https://site-a.com
agent-browser --session site2 open https://site-b.com

agent-browser --session site1 snapshot -i
agent-browser --session site2 snapshot -i

agent-browser session list
```

### Connect to Existing Chrome

```bash
# Auto-discover running Chrome with remote debugging enabled
agent-browser --auto-connect open https://example.com
agent-browser --auto-connect snapshot

# Or with explicit CDP port — 피터보이스에서는 데몬이 주입한 PV_CDP_PORT 를 쓴다(공유 맥 테넌트는 19000+uid)
# 여러 에이전트가 같이 쓰는 브라우저이므로 세션 이름 + --pin-tab 으로 내 탭을 묶는다 (아래 "Shared Browser" 절)
agent-browser --cdp "${PV_CDP_PORT:-9222}" --session myproj-lookup-cdp --pin-tab open https://example.com
agent-browser --cdp "${PV_CDP_PORT:-9222}" --session myproj-lookup-cdp --pin-tab snapshot -i
```

### Visual Browser (Debugging)

```bash
agent-browser --headed open https://example.com
agent-browser highlight @e1          # Highlight element
agent-browser record start demo.webm # Record session
agent-browser profiler start         # Start Chrome DevTools profiling
agent-browser profiler stop trace.json # Stop and save profile (path optional)
```

### Local Files (PDFs, HTML)

```bash
# Open local files with file:// URLs
agent-browser --allow-file-access open file:///path/to/document.pdf
agent-browser --allow-file-access open file:///path/to/page.html
agent-browser screenshot output.png
```

### iOS Simulator (Mobile Safari)

```bash
# List available iOS simulators
agent-browser device list

# Launch Safari on a specific device
agent-browser -p ios --device "iPhone 16 Pro" open https://example.com

# Same workflow as desktop - snapshot, interact, re-snapshot
agent-browser -p ios snapshot -i
agent-browser -p ios tap @e1          # Tap (alias for click)
agent-browser -p ios fill @e2 "text"
agent-browser -p ios swipe up         # Mobile-specific gesture

# Take screenshot
agent-browser -p ios screenshot mobile.png

# Close session (shuts down simulator)
agent-browser -p ios close
```

**Requirements:** macOS with Xcode, Appium (`npm install -g appium && appium driver install xcuitest`)

**Real devices:** Works with physical iOS devices if pre-configured. Use `--device "<UDID>"` where UDID is from `xcrun xctrace list devices`.

## Timeouts and Slow Pages

The default Playwright timeout is 60 seconds for local browsers. For slow websites or large pages, use explicit waits instead of relying on the default timeout:

```bash
# Wait for network activity to settle (best for slow pages)
agent-browser wait --load networkidle

# Wait for a specific element to appear
agent-browser wait "#content"
agent-browser wait @e1

# Wait for a specific URL pattern (useful after redirects)
agent-browser wait --url "**/dashboard"

# Wait for a JavaScript condition
agent-browser wait --fn "document.readyState === 'complete'"

# Wait a fixed duration (milliseconds) as a last resort
agent-browser wait 5000
```

When dealing with consistently slow websites, use `wait --load networkidle` after `open` to ensure the page is fully loaded before taking a snapshot. If a specific element is slow to render, wait for it directly with `wait <selector>` or `wait @ref`.

## ⚠️ Shared Browser (CDP) vs Dedicated Sessions — 멀티 에이전트 필수 규칙 (2026-08-20 실측)

여러 에이전트가 같은 머신에서 동시에 브라우저를 쓸 때의 규칙. 맥미니에서 탭 덮어쓰기 사고 3건 후 실측으로 확정됨.

0. **공유 맥(OS 계정이 여럿인 머신)에서 9222 는 다른 계정의 브라우저일 수 있다 (2026-11-22 실사고, KI-122).**
   맥의 127.0.0.1 포트는 계정 사이에 공유된다. 붙을 포트는 반드시 `${PV_CDP_PORT:-9222}`(데몬 주입)이고, 붙기 전에 소유를 한 줄로 확인한다:
   `/usr/sbin/lsof -nP -a -u $(id -u) -iTCP:${PV_CDP_PORT:-9222} -sTCP:LISTEN` 이 비어 있는데 `curl -s 127.0.0.1:${PV_CDP_PORT:-9222}/json/version` 이
   응답하면 남의 브라우저 — 붙지 않는다(`start-browser.sh` 는 이 경우 exit 2). `--auto-connect` 는 공유 맥에서 금지(남의 CDP 를 찾아 붙는다).
1. **CDP 공유 브라우저(`--cdp 9222`)의 활성 탭은 모든 접속자가 공유한다 — 세션 이름 + `--pin-tab` 으로 내 탭을 묶어라.**
   `--session` 만 나눠서는 다른 에이전트가 `open` 을 실행할 때 활성 탭이 그쪽으로 이동해 내 명령이 남의 탭에 들어간다.
   agent-browser **0.34.0 이상**은 `--pin-tab` 으로 세션마다 자기 탭을 묶는다(2026-12-04 실측 0.45.0: 남의 탭 읽기 0/40 ·
   남의 탭에 입력 0/30, 고정하지 않으면 30/30 틀림).
   ```bash
   # 이름은 담당·작업마다 다르게, 전용 세션에 쓰는 이름과 겹치지 않게 (예: <프로젝트>-<작업>-cdp)
   agent-browser --cdp "${PV_CDP_PORT:-9222}" --session myproj-lookup-cdp --pin-tab open <URL>   # 내 탭이 새로 생겨 묶인다
   agent-browser --cdp "${PV_CDP_PORT:-9222}" --session myproj-lookup-cdp --pin-tab snapshot -i
   agent-browser --cdp "${PV_CDP_PORT:-9222}" --session myproj-lookup-cdp --pin-tab tab close    # 끝나면 내 탭을 닫고
   agent-browser --cdp "${PV_CDP_PORT:-9222}" --session myproj-lookup-cdp close                  # 연결을 끊는다(공유 크롬은 안 닫힌다)
   ```
   - **세션 이름을 반드시 붙인다.** 이름 없이 `--pin-tab` 만 쓰면 모두가 `default` 세션의 탭 하나를 같이 써서 그대로 덮어쓴다.
   - **전용 세션과 같은 이름을 쓰지 않는다.** 같은 이름을 전용 세션으로 쓴 적이 있으면 첫 명령이 `tab_gone` 으로 멈추고,
     그 전용 세션이 떠 있는 중이면 `--cdp` 를 붙이는 순간 그 브라우저가 닫힌다.
   - **`tab_gone` 오류 = 묶어 둔 내 탭이 사라졌다**(내가 `tab close` 했거나, 누가 닫았거나, 크롬이 다시 떴다). `open` 을 포함해
     모든 명령이 멈춘다. **`tab new <URL>` 을 한 번 실행하면 새 탭이 묶여 풀린다.** 같은 이름을 다시 쓰는 작업은 첫 명령이
     `tab_gone` 일 수 있다.
   - `--pin-tab` 은 세션에 한 번 켜면 유지된다. `close` 만 하면 내 탭이 남아 같은 이름으로 다시 부를 때 이어 붙는다.
   - **일이 끝나면 `tab close` 로 내 탭을 닫아라**(다른 세션의 탭은 닫히지 않는다). 안 닫으면 공유 브라우저에 탭이
     쌓인다 — 남들이 계속 쓰는 브라우저라 아무도 안 치운다.
   - 고정은 **탭만** 나눈다. 쿠키·로그인은 프로필 하나를 같이 쓰고 누가 크롬을 다시 띄우면 전원의 탭이 사라진다.
     그래서 공유 브라우저는 여전히 **짧은 조회에만** 쓴다.
   - **옛 판(0.34.0 미만)** 은 `--pin-tab` 이 `Unknown command: --pin-tab` 으로 실패한다(`agent-browser --version` 으로 확인).
     옛 판에서는 `tab new` 로 내 탭 id(tN)를 확보하고 **매 명령 직전 `tab tN`** 으로 내 탭을 다시 활성화한다(완전하지 않다).
2. **별도 CDP 포트(9223 등)를 띄워도 격리되지 않는다.** agent-browser가 실행 중인 CDP 브라우저를 자동 탐색해 붙기 때문에 몇 초 만에 다른 에이전트의 페이지가 흘러들어온다. 포트 분리는 해법이 아니다.
3. **긴 작업(폼 작성·결제·다단계 플로우)은 반드시 전용 세션으로:**
   ```bash
   agent-browser --session <작업명> --restore <작업명> open <URL>
   ```
   `--session`은 CDP를 거치지 않는 독립 브라우저 인스턴스(쿠키·스토리지 분리)를 만들고, `--restore <키>`는 쿠키를 파일로 주기 저장해 인스턴스가 죽어도 복원한다.
4. **로그인이 필요한 전용 세션**: login-manager(로그인 관리) 프로젝트가 있는 환경에서는 세션명을 명시해 릴레이로 요청하면 그 세션에 로그인해 넘겨준다.
5. **구글은 헤드리스 브라우저 로그인을 차단한다** ("브라우저 또는 앱이 안전하지 않을 수 있습니다"). 구글 로그인 세션을 유지해야 하는 공유 브라우저는 headful(일반 창) 모드로 운영할 것 — `--headless=new`로 재기동하면 세션이 깨진다.

6. **여러 사이트를 훑을 때 탭을 새로 만들지 마라.** `open` 은 현재 탭을 재사용하므로
   (실측 확인) 사이트 목록을 도는 벤치마킹·조사에는 `open` 을 반복하면 그만이다.
   `tab new` 는 탭을 실제로 늘리고, 탭 하나가 렌더러 프로세스 하나다. 로그인 플로우나
   `target=_blank` 링크가 저절로 연 탭도 다 쓰고 나면 `tab close` 로 닫아라
   (2026-08-20: 로그인 자동화가 성공 페이지를 100개 넘게 쌓아 CPU 100%를 25시간 먹었다).

7. **작업이 끝나면 반드시 닫아라 — `agent-browser close`** (전용 세션이면 `--session <이름> close`).
   닫지 않으면 임시 프로필 크롬이 그대로 남는다. 인스턴스 하나가 렌더러·GPU·네트워크 헬퍼
   9~11 프로세스를 물고 있어서, 며칠치가 쌓이면 기계가 마비된다 — 2026-08-20 맥미니 실사고:
   방치된 인스턴스 14개(121 프로세스)가 CPU 575%를 먹어 로드 애버리지가 158까지 올랐다
   (10코어 기준 정상은 10 안팎). 가장 오래된 것은 13일째 돌고 있었다.
   운영 머신에는 24시간 넘은 인스턴스를 정리하는 리퍼(`scripts/ops/agent-browser-reaper.sh`)를
   걸어두지만, **그건 안전망이지 면허가 아니다.** 쓴 사람이 닫아라.

8. **판에 따라 달라지는 것 (0.33.0 ↔ 0.45.0, 2026-12-04 실측 — `agent-browser --version` 으로 확인).**
   - 0.33.1 부터 **1시간 명령이 없으면 데몬이 자기가 띄운 브라우저를 닫는다.** `--restore` 없는 전용 세션은 그때 로그인·탭을
     잃는다 → 전용 세션은 `--restore` 필수. 시간은 `~/.agent-browser/config.json` 의 `"idleTimeout"`(밀리초)으로 바꾼다.
   - 0.44.0 부터 **모르는 옵션은 오류**(전에는 무시되거나 파일 이름·선택자로 읽혔다) — `agent-browser <명령> --help` 로 확인.
     페이지가 새로 뜬 뒤 옛 `@eN` 을 쓰면 "no longer loaded" 오류 → `snapshot` 을 다시 찍는다.
   - 판이 바뀐 직후에는 `Daemon version mismatch detected, restarting` 이 한 번 나오고 세션이 다시 뜬다
     (`--restore` 세션은 로그인 유지, 열려 있던 페이지는 사라짐 → 다시 `open`).
   - 출력에 「Chrome … is behind the current stable release」 경고가 섞여도 **공유 브라우저를 다시 띄우거나
     `agent-browser install` 을 실행하지 마라**(공유 브라우저는 로그인 세션을 들고 있다).

## Session Management and Cleanup

When running multiple agents or automations concurrently, always use named sessions to avoid conflicts:

```bash
# Each agent gets its own isolated session
agent-browser --session agent1 open site-a.com
agent-browser --session agent2 open site-b.com

# Check active sessions
agent-browser session list
```

Always close your browser session when done to avoid leaked processes:

```bash
agent-browser close                    # Close default session
agent-browser --session agent1 close   # Close specific session
```

If a previous session was not closed properly, the daemon may still be running. Use `agent-browser close` to clean it up before starting new work.

## Ref Lifecycle (Important)

Refs (`@e1`, `@e2`, etc.) are invalidated when the page changes. Always re-snapshot after:

- Clicking links or buttons that navigate
- Form submissions
- Dynamic content loading (dropdowns, modals)

```bash
agent-browser click @e5              # Navigates to new page
agent-browser snapshot -i            # MUST re-snapshot
agent-browser click @e1              # Use new refs
```

## Annotated Screenshots (Vision Mode)

Use `--annotate` to take a screenshot with numbered labels overlaid on interactive elements. Each label `[N]` maps to ref `@eN`. This also caches refs, so you can interact with elements immediately without a separate snapshot.

```bash
agent-browser screenshot --annotate
# Output includes the image path and a legend:
#   [1] @e1 button "Submit"
#   [2] @e2 link "Home"
#   [3] @e3 textbox "Email"
agent-browser click @e2              # Click using ref from annotated screenshot
```

Use annotated screenshots when:
- The page has unlabeled icon buttons or visual-only elements
- You need to verify visual layout or styling
- Canvas or chart elements are present (invisible to text snapshots)
- You need spatial reasoning about element positions

## Semantic Locators (Alternative to Refs)

When refs are unavailable or unreliable, use semantic locators:

```bash
agent-browser find text "Sign In" click
agent-browser find label "Email" fill "user@test.com"
agent-browser find role button click --name "Submit"
agent-browser find placeholder "Search" type "query"
agent-browser find testid "submit-btn" click
```

## JavaScript Evaluation (eval)

Use `eval` to run JavaScript in the browser context. **Shell quoting can corrupt complex expressions** -- use `--stdin` or `-b` to avoid issues.

```bash
# Simple expressions work with regular quoting
agent-browser eval 'document.title'
agent-browser eval 'document.querySelectorAll("img").length'

# Complex JS: use --stdin with heredoc (RECOMMENDED)
agent-browser eval --stdin <<'EVALEOF'
JSON.stringify(
  Array.from(document.querySelectorAll("img"))
    .filter(i => !i.alt)
    .map(i => ({ src: i.src.split("/").pop(), width: i.width }))
)
EVALEOF

# Alternative: base64 encoding (avoids all shell escaping issues)
agent-browser eval -b "$(echo -n 'Array.from(document.querySelectorAll("a")).map(a => a.href)' | base64)"
```

**Why this matters:** When the shell processes your command, inner double quotes, `!` characters (history expansion), backticks, and `$()` can all corrupt the JavaScript before it reaches agent-browser. The `--stdin` and `-b` flags bypass shell interpretation entirely.

**Rules of thumb:**
- Single-line, no nested quotes -> regular `eval 'expression'` with single quotes is fine
- Nested quotes, arrow functions, template literals, or multiline -> use `eval --stdin <<'EVALEOF'`
- Programmatic/generated scripts -> use `eval -b` with base64

## Configuration File

Create `agent-browser.json` in the project root for persistent settings:

```json
{
  "headed": true,
  "proxy": "http://localhost:8080",
  "profile": "./browser-data"
}
```

Priority (lowest to highest): `~/.agent-browser/config.json` < `./agent-browser.json` < env vars < CLI flags. Use `--config <path>` or `AGENT_BROWSER_CONFIG` env var for a custom config file (exits with error if missing/invalid). All CLI options map to camelCase keys (e.g., `--executable-path` -> `"executablePath"`). Boolean flags accept `true`/`false` values (e.g., `--headed false` overrides config). Extensions from user and project configs are merged, not replaced.

## Deep-Dive Documentation

| Reference | When to Use |
|-----------|-------------|
| [references/commands.md](references/commands.md) | Full command reference with all options |
| [references/snapshot-refs.md](references/snapshot-refs.md) | Ref lifecycle, invalidation rules, troubleshooting |
| [references/session-management.md](references/session-management.md) | Parallel sessions, state persistence, concurrent scraping |
| [references/authentication.md](references/authentication.md) | Login flows, OAuth, 2FA handling, state reuse |
| [references/video-recording.md](references/video-recording.md) | Recording workflows for debugging and documentation |
| [references/profiling.md](references/profiling.md) | Chrome DevTools profiling for performance analysis |
| [references/proxy-support.md](references/proxy-support.md) | Proxy configuration, geo-testing, rotating proxies |

## Ready-to-Use Templates

| Template | Description |
|----------|-------------|
| [templates/form-automation.sh](templates/form-automation.sh) | Form filling with validation |
| [templates/authenticated-session.sh](templates/authenticated-session.sh) | Login once, reuse state |
| [templates/capture-workflow.sh](templates/capture-workflow.sh) | Content extraction with screenshots |

```bash
./templates/form-automation.sh https://example.com/form
./templates/authenticated-session.sh https://app.example.com/login
./templates/capture-workflow.sh https://example.com ./output
```
