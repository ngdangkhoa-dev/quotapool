# QuotaPool

**One local endpoint for all your own AI API keys.**

You have a Gemini key here, a Groq key there, maybe a second account's key
for the same provider — and every tool you use wants to be configured
separately, with no memory of which key just got rate-limited. QuotaPool
sits in front of all of them: your tools talk to **one** OpenAI-compatible
endpoint on localhost, and QuotaPool routes each request to the right
provider, rotates across **your own** keys, cools a key down when it hits a
429, fails the request over to the next key, and counts what every key has
done.

```bash
pip install .
cp examples/quotapool.toml quotapool.toml   # names env vars — never holds keys
export GEMINI_API_KEY_1="..." GEMINI_API_KEY_2="..." GROQ_API_KEY_1="..."
quotapool serve        # http://127.0.0.1:8799
```

Then point any OpenAI-compatible tool at `http://127.0.0.1:8799/v1` and use
model names like `gemini-2.5-flash` or `llama-3.3-70b-versatile` — the
routing table in the config decides where each model goes.

## What it is — and what it is not

QuotaPool manages **your own API keys, for your own tools**. That is the
whole idea, stated plainly:

- ✅ Rotation spreads your requests across your own keys so one key's
  rate-limit pause doesn't stop your work.
- ✅ Counters show you what each key has actually been used for.
- ❌ It is **not** a key-sharing or quota-farming tool. Keys are never
  shared between people, and QuotaPool does not create keys.
- ❌ It does **not** increase your total quota. Every key still has exactly
  the quota its provider gives it — QuotaPool just stops one exhausted key
  from being a single point of failure.

## How it works

```
your tools ──► POST /v1/chat/completions ──► model prefix routing
                                                  │  gemini-*  → Gemini
                                                  │  llama-*   → Groq
                                                  ▼
                                     key pool (round-robin)
                                       key #1 ──429──► cooldown
                                       key #2 ──200──► response
                                                  │
                                     counters → .quotapool/state.json
```

- **Routing** — `quotapool.toml` maps model-name patterns (fnmatch) to
  providers: `"gemini-*" = "gemini"`, `"llama-*" = "groq"`, … Each provider
  has an OpenAI-compatible `base_url` (Gemini via its OpenAI-compatible
  endpoint, Groq natively). Any OpenAI-compatible upstream works.
- **Keys live in environment variables only.** The config lists variable
  *names* (`keys_env = ["GEMINI_API_KEY_1", "GEMINI_API_KEY_2"]`); unset
  variables are skipped. Keys are referred to by label (`gemini#1`) in
  every log, status page and error — **key values are never printed,
  logged, or written to disk anywhere.**
- **Rotation + cooldown** — round-robin across healthy keys. A 429 puts
  that key on cooldown and the request is retried with the next key
  automatically: `Retry-After` wins when the provider sends it, otherwise
  60 s for a plain rate limit, or a longer 3600 s when the error body looks
  like daily-quota exhaustion (simple keyword heuristic — see below). If
  every key is cooling down, you get a clear 429 saying so.
- **Usage counters** — `.quotapool/state.json` stores **counts only**: per
  provider + key label, number of requests, number of 429s, last-used time.
  No prompts, no responses, no keys — ever.
- **Status** — `GET /status` returns JSON, or a small readable HTML page
  in a browser. `quotapool status` prints the same counters in a terminal;
  `quotapool check` validates your config and reports how many keys each
  provider has ready (names only, never values).

## Commands

| Command | What it does |
|---|---|
| `quotapool serve [--port N]` | Run the local proxy (default `127.0.0.1:8799`) |
| `quotapool status` | Print per-key counters from the state file |
| `quotapool check` | Validate config; report key availability per provider |

## Honest limitations

- **No streaming yet.** Responses are read in full and then returned
  (no SSE pass-through). Streaming is top of the roadmap.
- **Cooldown classification is a heuristic.** Apart from `Retry-After`,
  telling "daily quota exhausted" from "slow down a minute" is done by
  looking for keywords (`quota`, `daily`, …) in the error body. It is
  configurable, and it can guess wrong — the consequence is only a longer
  or shorter pause for that key.
- **Localhost tool.** QuotaPool binds to `127.0.0.1` by design. It has no
  authentication of its own; do not expose it to a network.
- **Counters are per-machine.** The state file is local; two machines
  running QuotaPool keep separate counts.
- Upstream timeout defaults to 120 s and is configurable.

## Demo (no keys, no network)

```bash
python examples/demo_local.py
```

Spins up a fake provider that rate-limits the first key once, runs a real
QuotaPool in front of it, and fires 3 requests: round-robin serves #1 then
#2, the third request hits the 429 on #1 and is transparently rescued by
#2 — then prints `/status` with #1 on cooldown.

## Roadmap

- SSE streaming pass-through
- Per-key daily budget caps with warnings
- More upstream adapters (non-OpenAI-shaped APIs)
- Sibling tools in this series: **BossEye** (visual acceptance gate),
  **TwoMinds** (AI council cross-check), UndoAI, AIReview, ContextMeter,
  Checkpoint

## Tiếng Việt

QuotaPool là một cổng trung gian chạy ngay trên máy bạn: mọi tool AI của
bạn chỉ cần trỏ vào **một địa chỉ duy nhất** (`127.0.0.1:8799`, tương thích
OpenAI), còn QuotaPool lo phần còn lại — định tuyến theo tên model, xoay
vòng giữa **các key của chính bạn**, cho key vừa dính 429 "nghỉ" một lúc
rồi tự chuyển request sang key kế tiếp, và đếm usage của từng key.

Nói rõ để khỏi hiểu lầm: đây là tool quản lý key **của chính người dùng**
cho tool của chính họ — không chia sẻ key, không farm key, và **không làm
tăng tổng quota**; mỗi key vẫn giữ nguyên hạn mức nhà cung cấp cấp cho nó.
Key chỉ nằm trong biến môi trường, không bao giờ bị in ra log, trang trạng
thái hay file dữ liệu — file state chỉ lưu số đếm, không lưu nội dung hội
thoại. Xem `examples/demo_local.py` để chạy thử toàn bộ bằng upstream giả,
không cần key thật.

## License

MIT © 2026 Nguyen Dang Khoa / K-tech
