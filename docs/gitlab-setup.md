# GitLab setup

How to get every GitLab value the agent needs and where to put it. All values
go into `.env` (gitignored). Never paste a token into chat, an issue, a commit
or a shell command that ends up in your history.

Target: self-managed GitLab 19.2. Menu labels can differ slightly between
GitLab versions; the GitLab docs for your version are the reference.

| Setting | What it is | Needed from |
| --- | --- | --- |
| `GITLAB_URL` | Base URL of your GitLab instance | T-08 (GitLab client) |
| `GITLAB_TOKEN` | Access token of the bot that reads MRs and posts reviews | T-08 |
| `GITLAB_PROJECT_ALLOWLIST` | Projects the agent may process | T-07 (webhook) |
| `GITLAB_WEBHOOK_SECRET` | Signing token of the project webhook (`whsec_...`) | T-07, real deliveries only |

For the T-08 manual check you also need a test merge request (its IID) and a
GitLab username to look up.

## 1. GitLab URL

The address you open GitLab with, without a trailing slash and without
`/api/v4`:

```dotenv
GITLAB_URL=https://gitlab.example.com
```

## 2. Bot access token

The agent acts as a bot: it reads merge requests and diffs, and later posts
review discussions. Use a dedicated identity, not your personal account, so its
comments are recognisable and its access can be revoked on its own.

Pick one of the two options below.

### Can I use my personal token?

Yes for reading, no for publishing. GitLab attributes every API action to the
token's owner, so with your personal token every review comment would appear
as written by you:

- MR authors cannot tell your comments from the agent's; a model's "Changes
  requested" reads as your verdict.
- Notifications go out in your name.
- The token reaches everything you can reach, not only the allowlisted
  projects; a leaked `.env` is a leaked account.
- Stopping the agent means revoking your own token.

What is fine: a personal token with only the **`read_api`** scope and a short
expiry for read-only work such as the T-08 GitLab client and its manual check.
It cannot post anything, even by mistake.

Before the agent publishes reviews (T-24), switch `GITLAB_TOKEN` to a bot token
(option A or B). No code change is needed. The specification assumes a
dedicated bot user (SPEC.md, assumptions).

### Option A: project or group access token (recommended)

GitLab creates a bot user for the token automatically. A project token covers
one project; a group token covers every project in the group, which suits an
allowlist with several projects.

1. Open the project (or group) → **Settings → Access tokens**.
2. **Add new token**:
   - **Token name**: `ai-pr-review-agent` (this becomes the bot's display name).
   - **Expiration date**: set one (e.g. 90 days) and note it for rotation.
   - **Role**: **Developer**. Reporter is enough to read MRs and members
     (T-08), but posting review discussions (T-24) needs Developer.
   - **Scopes**: `api`. `read_api` is enough for T-08 alone, but the agent
     posts comments later, which needs `api`.
3. **Create** and copy the token. It is shown only once.

Project and group access tokens may be disabled on your instance or group. If
the menu is missing, ask an administrator or use option B.

### Option B: bot user with a personal access token

1. An administrator creates a user, e.g. `review-bot` (**Admin → Users → New
   user**).
2. Add the bot to each allowlisted project as **Developer** (project →
   **Manage → Members → Invite members**).
3. Sign in as the bot → avatar → **Edit profile → Access tokens → Add new
   token**:
   - **Token name**: `ai-pr-review-agent`
   - **Expiration date**: set one.
   - **Scopes**: `api`
4. **Create** and copy the token.

### Put it into `.env`

Open `.env` in an editor and paste the token there:

```dotenv
GITLAB_TOKEN=glpat-...
```

### Check the token (optional, before T-08 exists)

This reads the token without echoing it or saving it in shell history, then
asks GitLab who it belongs to:

```bash
read -rs GL_TOKEN && echo
curl --silent --header "PRIVATE-TOKEN: $GL_TOKEN" "https://gitlab.example.com/api/v4/user" \
  | python3 -c 'import json,sys; u=json.load(sys.stdin); print(u.get("username"), u.get("bot", False))'
unset GL_TOKEN
```

Expected: the bot's username and `True` for option A. `401 Unauthorized` means
the token is wrong, expired or revoked.

## 3. Project allowlist

The agent processes events only from listed projects; an empty list processes
nothing. Each entry is a project path or a numeric project ID:

- **Path**: the part of the project URL after the host, e.g.
  `https://gitlab.example.com/platform/payments` → `platform/payments`.
- **ID**: on the project overview page, the **⋮** menu (top right) → **Copy
  project ID**.

```dotenv
GITLAB_PROJECT_ALLOWLIST=platform/payments,123
```

The bot must be a member of every listed project (automatic for option A).

## 4. Test merge request and username (T-08 manual check)

- **MR IID**: the number in the MR URL, e.g.
  `.../platform/payments/-/merge_requests/17` → `17`. Use a small MR with a few
  changed files.
- **Username**: any project member, e.g. yours (avatar → your `@username`).

```bash
uv run python -m app.gitlab mr platform/payments 17
uv run python -m app.gitlab access platform/payments your.username
```

## 5. Webhook signing token (real deliveries)

Only needed to let GitLab call the agent. Local testing with
`python -m app.webhook send` or the Postman collection uses the generated value
already in `.env`.

1. Project → **Settings → Webhooks → Add new webhook**.
2. **URL**: `https://<agent-host>/webhook`. GitLab must be able to reach it.
   For a local machine, use a tunnel, or have an administrator allow local
   network requests (**Admin → Settings → Network → Outbound requests**).
3. **Signing token**: generate it in the form and copy the `whsec_...` value.
   Leave the legacy **Secret token** field empty: the agent rejects
   `X-Gitlab-Token` and accepts only signed deliveries.
4. **Trigger**: **Merge request events** only. Push events are not needed: a
   new commit on an MR arrives as a merge request `update` event. The agent
   acknowledges push events and ignores them.
5. Keep **Enable SSL verification** on for an HTTPS URL. **Add webhook**.

```dotenv
GITLAB_WEBHOOK_SECRET=whsec_...
```

Restart the API after changing it (`./scripts/run-api.sh` restarts a running
instance). In Postman, update `webhook_secret` in the environment too. Then use
**Test → Merge request events** on the webhook: **Recent events** should show
HTTP 200.

## Check the configuration

```bash
uv run python -m app.config
```

Prints every setting with secrets shown as `***`. A missing or invalid value
exits with status 2 and names the setting.

## Rotation and revocation

- Rotate the token before it expires (**Settings → Access tokens → Rotate**),
  update `.env` and restart the API and worker.
- If a token leaks, revoke it at once on the same page and create a new one.
- Regenerating the webhook signing token invalidates the old one; update `.env`
  and restart the API.
