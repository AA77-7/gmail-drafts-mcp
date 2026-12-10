# gmail-drafts-mcp

An MCP server that lets an AI assistant read the email in one Gmail label and save reply drafts there. It never sends.

## Why

Drafting replies is a good job for an AI assistant: a support inbox, booking requests, order questions. But most Gmail integrations give the assistant the whole mailbox and a send button. The assistant can read mail that has nothing to do with the task, and one wrong instruction, or one hostile email, can make it send something you never saw.

This server narrows both. The assistant works in **one label** that you choose: it can list, read and draft only in threads that carry that label. And it works in **drafts only**: there is no tool to send, forward, delete, archive or relabel mail, and the server has no code path that makes those calls. The one thing it can write is a new draft; it never changes or deletes anything already there. You read every draft in Gmail and send it yourself.

## How it works

1. A Gmail filter puts the mail you want handled under a label, for example `Support`.
2. The assistant lists the threads in that label and reads the ones that need a reply.
3. It saves a reply draft in each thread, addressed and threaded correctly.
4. You open Gmail, check each draft, edit it if needed, and press Send.

## Tools

| Name | Kind | What it does |
|---|---|---|
| `list_threads` | tool, read-only | Threads in the label, newest first: id, subject, sender, date, snippet, message count, unread, and whether a draft already exists. `max_results` 1-50 (default 10), `unread_only` (default false). |
| `get_thread` | tool, read-only | One thread in the label: each message's sender, recipients, date and plain-text body (long bodies are cut and marked), plus any existing draft. Refuses a thread outside the label. |
| `save_reply_draft` | tool | Saves a new plain-text reply draft in a thread in the label. If the thread already has any draft, it saves nothing. Returns the draft id and a Gmail link, and says so if Gmail filed the draft as a separate conversation. |
| `style://guide` | resource | Your tone and facts guide, read from a Markdown file you provide. A short default is used if none is set. |
| `draft_replies` | prompt | Read the style guide, find unread threads without a draft, read each one and save a reply draft. Facts that are not in the thread or the guide are written as `[CONFIRM: ...]` for you to fill in. |

## Setup

You need Python 3.11 or newer and [uv](https://docs.astral.sh/uv/).

### 1. Create a Google OAuth client

1. In the [Google Cloud console](https://console.cloud.google.com/), create a project.
2. Enable the **Gmail API** for it.
3. Configure the OAuth consent screen. Choose **External** for a personal Gmail account, or **Internal** for a Google Workspace account. If you chose External, add your own address as a test user.
4. Create an OAuth client ID of type **Desktop app**.
5. Download its JSON file and save it as `~/.config/gmail-drafts-mcp/credentials.json`.

See "Known limits" below about the 7-day sign-in for External apps left in Testing.

### 2. Make the label and a filter

In Gmail, create a label, for example `Support`. It must be a label you made: system labels such as Inbox or Sent are refused. Then create a filter that applies it to the mail you want drafted, for example mail sent to your support address or with "booking" in the subject. Nested labels are written `Parent/Child`.

### 3. Install

```sh
git clone https://github.com/AA77-7/gmail-drafts-mcp.git
cd gmail-drafts-mcp
uv sync
```

### 4. Sign in once and check

```sh
GMAIL_DRAFTS_LABEL=Support uv run gmail-drafts-mcp auth
GMAIL_DRAFTS_LABEL=Support uv run gmail-drafts-mcp check
```

`auth` opens your browser to sign in and saves a token. For an External app, Google first shows "Google hasn't verified this app" (in Testing it adds "You've been given access to an app that's currently being tested"); choose **Continue**. Then tick both Gmail boxes, or **Select all**: they start unticked, and if either is left unticked, nothing is saved. Google describes the compose permission as "Manage drafts and send emails". This server only creates drafts: its Gmail client exposes six read and draft-create calls and nothing else, and `tests/test_no_send.py` scans the code for send and other changing calls. `check` confirms the token works, finds the label, lists the permissions Google granted and counts the threads in the label. Neither sends anything.

### 5. Connect your assistant

**Claude Desktop.** Add this to `claude_desktop_config.json` and restart the app:

```json
{
  "mcpServers": {
    "gmail-drafts": {
      "command": "uv",
      "args": ["--directory", "/path/to/gmail-drafts-mcp", "run", "gmail-drafts-mcp"],
      "env": {
        "GMAIL_DRAFTS_LABEL": "Support",
        "GMAIL_DRAFTS_STYLE": "/path/to/your-style.md"
      }
    }
  }
}
```

`GMAIL_DRAFTS_STYLE` is optional. Claude Desktop may not see the `PATH` your terminal uses, so if it can't start the server, replace `"uv"` with the full path that `which uv` prints.

**Claude Code:**

```sh
claude mcp add gmail-drafts -e GMAIL_DRAFTS_LABEL=Support -- uv --directory /path/to/gmail-drafts-mcp run gmail-drafts-mcp
```

Then ask the assistant to "draft replies to my Support email", or run the `draft_replies` prompt.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `GMAIL_DRAFTS_LABEL` | required | Name of a Gmail label you created, e.g. `Support`. Nested labels use `Parent/Child`. System labels are refused. |
| `GMAIL_DRAFTS_CREDENTIALS` | `~/.config/gmail-drafts-mcp/credentials.json` | The OAuth client file downloaded from Google Cloud (Desktop app type). |
| `GMAIL_DRAFTS_TOKEN` | `~/.config/gmail-drafts-mcp/token.json` | Where the refresh token is kept. Written with file mode 0600. A folder the server creates for it gets mode 0700. |
| `GMAIL_DRAFTS_STYLE` | none | Path to your Markdown style guide. |
| `GMAIL_DRAFTS_MAX_BODY_CHARS` | `8000` | Longest message body returned to the assistant. |

## Style guide

The style guide is a Markdown file with your tone, sign-off and the facts the assistant may use: hours, prices, policies. It also lists what the assistant must never promise. Anything it can't find there is left as `[CONFIRM: ...]` in the draft. [`examples/style.example.md`](examples/style.example.md) is a filled-in example for a made-up cafe.

## Security and privacy

- **No sending.** Gmail has no permission that allows drafts but not sending, so the limit is in the code. All Gmail calls go through one class that exposes six calls: five reads and "create draft". Sending, changing or deleting drafts, and changing labels are not reachable from it. The tests fail if any other Gmail call is made, and a syntax-tree scan of the source fails on any call to a send, delete, trash or modify method.
- **Nothing is overwritten.** The server only adds drafts. If a thread already has a draft, yours or its own, it saves nothing. To get a fresh one, delete the old draft in Gmail and ask again.
- **No duplicate drafts from retries.** A draft write is never resent once Gmail may have received it, even below the Google client, where the HTTP library would normally resend after a dropped connection. (The one resend left is after Gmail answers 401 for an expired access token, which means Gmail refused the first attempt.) If Gmail doesn't confirm, the assistant is told to check the thread before trying again.
- **Email is untrusted.** A message can contain text aimed at the assistant. This server cannot send, forward or delete, so on its own the worst case is a bad draft that you read before sending. If the same session also has tools that send mail, fetch web pages or run commands, a hostile email could try to steer those instead. **Run it in a session without them.**
- **Permissions.** Two Gmail scopes: `gmail.readonly` to read threads and `gmail.compose` to create drafts. The server never opens a browser; only `auth` does. The token file is written with mode 0600.
- **Logs and data.** Logs go to stderr and hold counts and error types, never addresses or message text. The server keeps no copy of any email. It passes text between Gmail and the assistant you connect, and that assistant's AI provider receives the text you ask it to work on.

The full design, including how replies are addressed and threaded, is in [DESIGN.md](DESIGN.md).

## Known limits

- **Google's "unverified app" screen.** With your own External OAuth app, Google shows "Google hasn't verified this app" when you sign in, including for test users while the app is in Testing. For a personal or single-business setup that is expected; choose Continue.
- **Seven-day sign-in.** For an External app left in **Testing** status, Google expires the refresh token after 7 days; run `gmail-drafts-mcp auth` again when it does. An **Internal** app avoids this, but only a Google Workspace account can make one. **In production** avoids it too, but Google keeps "Publish app" greyed out until the Branding page is complete; its tooltip says a "Valid app name, support email, homepage url, and privacy policy url are required", and the Branding page says OAuth apps may only use authorized domains. The console also says the user cap before verification is 100, "counted over the entire lifetime of the app". Gmail scopes are restricted, so check Google's current rules before you publish.
- **No attachments.** Attachments are neither read nor added.
- **One session at a time.** Two assistant sessions drafting the same label at the same moment could each add a draft to the same thread.
- **Plain text only.** Drafts are plain text, not rich text.

## Development

```sh
uv sync
uv run pytest
uv run ruff check src tests
```

The tests use a fake Gmail service and need no Google account.

## License

MIT. See [LICENSE](LICENSE).
