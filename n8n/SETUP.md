# n8n Cloud setup

Two workflows. The first is the agent; the second keeps Neon's compute awake so
your colleague's first message doesn't sit waiting for it to spin up.

Import `workflow_audience_agent.json` and `workflow_keepwarm.json` as a
starting point, but **treat this document as authoritative** — n8n changes node
parameter shapes between versions, and a JSON that silently imports with a
missing field is harder to debug than building four nodes by hand.

---

## Before you start

Deploy the tool server to Render first (**New → Blueprint**, point it at the
repo; it reads `render.yaml`). You need three values:

| Value | Where it comes from |
|---|---|
| Base URL | Render dashboard, e.g. `https://texttosql-tools.onrender.com` |
| Bearer token | Render → your service → Environment → `TOOL_SERVER_TOKEN` |
| Anthropic API key | console.anthropic.com |

**Verify the deploy before touching n8n:**

```bash
python scripts/try_tools.py --base https://texttosql-tools.onrender.com \
                            --token "$TOOL_SERVER_TOKEN"
```

Twelve green steps means every tool n8n is about to call already works. If step
12 (the 401 check) is the only red one, your token is wrong — fix it here, not
in the workflow. Debugging auth through an n8n execution log is considerably
less pleasant than through a terminal.

---

## Credentials to create first

In n8n → **Credentials → Add credential**:

1. **Anthropic account** — your API key.
2. **Slack API** (OAuth2 or a bot token) — see the Slack app section below.
3. **Header Auth**, named `Tool server token`:
   - Name: `Authorization`
   - Value: `Bearer <your token>`

Creating the header credential rather than typing the header into each node
matters: credentials are encrypted at rest and are stripped when a workflow is
exported. A token typed into a node parameter travels with the JSON, which is
how secrets end up in Git.

---

## Workflow 1 — the audience agent

### Node 1: Slack Trigger

- Trigger on **App Mention** (and **Message** if you want DMs to work).
- Select your Slack credential.
- Turn **Download Files** off; it's noise here.

### Node 2: HTTP Request — "Fetch system prompt"

- Method `GET`, URL `<render-url>/prompt`
- Authentication → **Generic Credential Type** → **Header Auth** → `Tool server token`

This is the node people are tempted to skip by pasting the prompt into the
Agent node instead. Don't. The prompt is ~7,000 characters of interpretation
rules that you will edit dozens of times, it lives in `app/semantic_layer.py`
under version control, and your eval scores only describe production if
production is reading that same file. A pasted copy goes stale within a day and
nothing warns you.

### Node 3: AI Agent

- Type: **AI Agent** (Tools Agent)
- **Text**: `={{ $('Slack Trigger').item.json.text }}`
- **Options → System Message**:
  ```
  ={{ $('Fetch system prompt').item.json.system_prompt }}
  ```

Sub-nodes to attach:

**Chat model** → Anthropic Chat Model
- Model: `claude-sonnet-5`
- Temperature: `0` — you want reproducible filters, and this is a
  classification problem, not a creative one.

**Memory** → Simple Memory (Window Buffer)
- Session ID: **Custom Key**
- Key: `={{ $('Slack Trigger').item.json.thread_ts || $('Slack Trigger').item.json.ts }}`
- Context window length: `10`

Keying memory on the Slack thread is what makes *"now just the ones in
Germany"* work. Get this wrong — key it on user ID, or leave it on the default
— and every refinement either starts from scratch or bleeds context between
unrelated conversations. It's the single most common reason these bots feel
broken.

**Tools** → three **HTTP Request Tool** nodes:

| Tool name | Method | URL |
|---|---|---|
| `count_contacts` | POST | `<render-url>/tools/count_contacts` |
| `preview_contacts` | POST | `<render-url>/tools/preview_contacts` |
| `breakdown_contacts` | POST | `<render-url>/tools/breakdown_contacts` |

For each: Authentication → Generic → Header Auth → `Tool server token`.
Body: **Using JSON** with **Let the model specify the whole body**.

Tool descriptions (n8n shows these to the model, so they matter):

- **count_contacts** — "Count contacts matching a filter. Call this FIRST for
  any audience request. Body is a JSON filter object; valid fields and values
  are listed in the system prompt. Cheap, safe to call repeatedly."
- **preview_contacts** — "Return a sample of matching contacts. Same filter
  fields as count_contacts, plus an optional integer `limit` (max 100). Email
  and phone are withheld until purchase. Call only after counting."
- **breakdown_contacts** — "Group matching contacts by one dimension and count
  each group. Same filter fields plus a required `dimension`, one of:
  seniority_level, job_function, industry, company_size_band, country, state."

### Node 4: Slack — Send Message

- Channel: `={{ $('Slack Trigger').item.json.channel }}`
- Text: `={{ $json.output }}`
- **Options → Thread TS**: `={{ $('Slack Trigger').item.json.thread_ts || $('Slack Trigger').item.json.ts }}`

Replying in-thread rather than in-channel is what makes the memory key above
line up with what the user sees.

---

## Workflow 2 — keep warm

- **Schedule Trigger**, every 5 minutes
- **HTTP Request**, `GET <render-url>/health`, no auth needed

Render's paid plan keeps the web service always on, so the only cold start
left is Neon scaling its compute from zero — roughly one to three seconds on
the first query after an idle period. That reads as "broken" to someone
testing it for the first time. One request every five minutes prevents it.

Turn it off when you're not actively demoing — it burns Neon compute hours
around the clock, and the free tier gives you 100 per month.

---

## Slack app

1. api.slack.com/apps → **Create New App → From scratch**
2. **OAuth & Permissions → Bot Token Scopes**: `app_mentions:read`,
   `chat:write`, `im:history`, `im:read`, `im:write`, `files:write`
3. **Event Subscriptions → Enable**, paste the webhook URL from your n8n Slack
   Trigger node, then subscribe to bot events `app_mention` and `message.im`
4. **Install to Workspace**, copy the Bot User OAuth token into the n8n Slack
   credential

n8n gives you separate test and production webhook URLs. The test URL only
listens while you have the editor open with "Listen for test event" active —
if events stop arriving the moment you close the tab, that's why. Activate the
workflow and register the production URL with Slack.

---

## Trying it

In Slack:

```
@audiencebot CIOs and CTOs at US financial services companies with over 1000 employees
```

then, in the same thread:

```
how does that split by industry?
now just the ones in Germany
```

The third message is the real test. If it comes back with German CIOs at large
financial services companies, memory and prompt wiring are both correct. If it
comes back with *every* contact in Germany, the agent dropped the earlier
filter — check the memory session key first.

---

## When something misbehaves

**Agent invents an industry value.** Expected, occasionally. The tool server
returns 422 with the legal values in the message and the agent retries. If it
loops instead of recovering, the Agent node's max iterations is too low — raise
it to 8.

**"Invalid or missing bearer token".** The Header Auth credential value needs
the word `Bearer` and a space before the token. Easy to omit.

**First message of the day is slow, later ones are fast.** Cold starts. Enable
the keep-warm workflow.

**Refinements lose earlier filters.** Memory session key. It must be the Slack
thread, not the user or the channel.

**Evals pass but Slack behaves differently.** The Agent node has a system
message pasted in rather than the expression referencing the fetch node. This
is the failure mode the `/prompt` endpoint exists to prevent, and it's worth
checking first because it looks like a model problem and isn't.
