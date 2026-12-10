# Design

## What it is

`gmail-drafts-mcp` is a Model Context Protocol (MCP) server. It lets an AI assistant (Claude Desktop, Claude Code, or any MCP client) read the email threads under **one Gmail label** and save **reply drafts** in those threads. It never sends email. A person opens Gmail, reads each draft, edits it if needed, and sends it.

## Why it exists

Drafting replies is a good job for an AI assistant: a support inbox, booking requests, order questions. But most Gmail integrations give the assistant the whole mailbox and a send button. That is a bad trade for a small business:

- the assistant can read everything, including mail that has nothing to do with the task;
- one wrong instruction, or one malicious email, can make it send something you never saw.

This server narrows both:

1. **One label.** You choose a label, for example `Support`, and a Gmail filter puts the right mail there. The assistant can list and read only threads that carry that label, and can draft only in those threads.
2. **Drafts only, and only new ones.** There is no send, forward, delete, archive or label-change tool, and the server has no code path that makes those calls (see "The no-send guarantee"). The one thing it can write is a new draft. It never changes or deletes anything already in the mailbox, including drafts.

## Tools, resource and prompt

| Name | Kind | What it does |
|---|---|---|
| `list_threads` | tool, read-only | Threads in the label, newest first: id, subject, sender, date, snippet, message count, unread, and whether a draft already exists. `max_results` 1-50 (default 10), `unread_only` (default false). |
| `get_thread` | tool, read-only | One thread in the label: each message's sender, recipients, date and plain-text body (long bodies are truncated and marked), plus any existing draft. Refuses a thread outside the label. |
| `save_reply_draft` | tool | Saves a new plain-text reply draft in a thread in the label, addressed to the right person, with correct reply headers. If the thread already has any draft, it saves nothing. Returns the draft id, a Gmail link, and `in_thread`, which is false if Gmail filed the draft as a separate conversation. |
| `style://guide` | resource | Your tone and facts guide, read from a Markdown file you provide (prices, hours, policies, sign-off). A short default is used if none is set. |
| `draft_replies` | prompt | A ready-made instruction: read the style guide, find unread threads without a draft, read each one, save a reply draft, and never invent facts that are not in the thread or the guide. Anything unknown is written as `[CONFIRM: ...]` for the person to fill in. |

The read-only tools carry the MCP `readOnlyHint` annotation. `save_reply_draft` is not marked destructive: it only adds.

**The label is looked up by name on every call**, so if it is renamed and a new label takes its name, the server follows the name it was configured with.

**"In the label" means the thread.** A thread counts as in the label if any message in it carries the label. Your own replies in that conversation usually won't carry the filter's label, and the assistant needs them for context, so they are included. Membership is checked every time a thread is fetched, so a thread you take out of the label drops out of `list_threads` and is refused by the other tools from then on. Messages in the trash or spam don't count, and nothing from them is shown, not even their subject.

**Only a label you created.** System labels (INBOX, SENT, SPAM and the rest) are never matched, even by a name like `Inbox`, so a setting can't open a whole section of the mailbox.

## It only adds drafts

An earlier design let the assistant replace its own draft if nobody had edited it. That can't be made safe: Gmail has no conditional update, so a person can save an edit in the moment between the server's check and its write, and the edit would be lost. So the server has no update call at all:

- If a thread already holds any draft (yours or the server's), `save_reply_draft` saves nothing and says so. To get a fresh draft, delete the old one in Gmail and ask again.
- Drafts the server writes carry a header, `X-Gmail-Drafts-MCP: v1`, so `get_thread` can say which drafts came from the server. It is a label for you, not a permission: nothing the server does depends on it.

## The no-send guarantee

Gmail has no permission that allows drafts but not sending. The `gmail.compose` scope, which drafts need, also allows sending. So the guarantee comes from the code, and it is built to be checked:

- **One gateway.** All Gmail API access goes through one class, `GmailGateway` in `gmail.py`. No other module imports the Google API client.
- **A restricted client, not just a list.** The gateway never holds the full Google client. It holds a wrapper that exposes only six call chains: `users.getProfile`, `users.labels.list`, `users.threads.list`, `users.threads.get`, `users.drafts.list` and `users.drafts.create`. `users.messages` is not reachable at all, and `users.drafts` offers only `list` and `create` (no `send`, `update`, `get` or `delete`), so code asking for anything else fails before anything reaches Google. A test builds the real Google client and probes the wrapper for the blocked calls.
- **What it is and isn't.** This protects against mistakes in the server's own code, and the tests check it. It is not a sandbox: someone who edits the code could still reach the full client.
- **Tests that would catch a regression.** The gateway and tool tests run against a fake Gmail service that records every call, and the suite fails if any call outside that set is made. The transport tests run the real Google client and HTTP library against local servers. A syntax-tree scan of `src/` fails on any call to a method named `send`, `delete`, `trash`, `untrash`, `modify`, `batchModify`, `batchDelete`, `insert`, `import_`, `messages`, `watch`, `stop`, `update` or `patch`, including through `getattr` with a literal name. It inspects calls, not text, so a comment or docstring that names them can't trip it.

## Errors and retries

- Read calls are retried up to three times (after 1, 2 and 4 seconds) on rate limits, server errors and network failures. Gmail reports some rate limits as HTTP 403; those are retried too, not treated as a sign-in problem.
- Creating a draft is **never** retried, because a retry after a lost reply could leave two drafts. That holds below the Google client too: the HTTP library (`httplib2`) normally resends a request when a connection drops before the reply arrives, and for writes the server blocks that resend and follows no redirects. Each write goes out on a fresh connection, so a connection Gmail closed while idle can't swallow it. The one resend left is Google's sign-in layer repeating a request after Gmail answers 401 (an expired access token): Gmail refused the first attempt, so nothing is duplicated. The sign-in token refresh itself (a POST to the token host, port and path in your credentials, never Gmail's own host) is not limited this way; repeating it is harmless.
- If Gmail rejects a draft as invalid (a 4xx error other than sign-in, not-found, rate-limit or timeout responses, which have their own handling), the tool says nothing was saved. The same goes when Google's sign-in library reports that the token refresh failed: the refresh runs before the write is sent (or after Gmail refused it with 401), so nothing was saved. A raw connection reset or timeout during the refresh is not reported that way by the library, so the tool calls that result unknown, which is the safe direction. If Gmail does not confirm a write, for any other reason, the tool says the draft may or may not exist and asks the assistant to check the thread first.
- **Stale connections.** A server that drops an idle connection may close it cleanly, which `httplib2` handles by reconnecting, or reset it, which `httplib2` reports as an error while keeping the dead socket for the next request. So a connection idle for more than 60 seconds is reopened before use, and a connection that failed is never reused. Reads that still hit a dropped connection are retried like any other network error. The tests run the real Google client against local servers that drop idle connections both ways.
- The account's email address, used for the Gmail link, is read before the draft is written, so a failure there leaves nothing saved.
- Every request has a 30-second network timeout.
- Whether a thread already has a draft is checked two ways: drafts shown inside the thread, and the account's draft list. Past 10,000 drafts the list can't be completed, so `save_reply_draft` saves nothing and says why; the read tools still work, using what the thread shows.

## Permissions (OAuth scopes)

Exactly two: `gmail.readonly` (to read threads in the label) and `gmail.compose` (to create drafts). Both are requested by `gmail-drafts-mcp auth`. Google's consent screen lets you untick either one; if you do, or if Google returns no refresh token, `auth` saves nothing, keeps any earlier sign-in, and says why. The token is written to a temporary file and moved into place, so an interrupted write can't destroy a working sign-in. The server itself never opens a browser. If the token is missing or revoked, every tool returns a clear message telling you to run `gmail-drafts-mcp auth`.

## How a reply is built

- **To:** the `Reply-To` of the latest message from someone other than you (every address, if it lists several), falling back to that message's `From`. If neither holds a usable address, no draft is saved. A display name over 100 characters is dropped, keeping the address. "From you" means Gmail labelled it `SENT`. That catches send-as aliases, which an address comparison would miss. Drafts, trash, spam and bounce notices (`mailer-daemon@`, `postmaster@`) are skipped too.
- **Subject:** the thread subject with `Re: ` added, unless it already starts with `Re:` (in any case).
- **Threading:** Gmail files a draft in a thread only if its threading headers are valid, so a message without a usable `Message-ID` gets no draft (otherwise it would land on its own, and a second run would draft again). `In-Reply-To` is that message's `Message-ID`. `References` is its `References` plus its `Message-ID`, kept to the first and the latest 19 ids. Each id must have the msg-id shape (`<left@right>`, printable ASCII, no spaces) and be at most 900 characters; anything else is dropped. Valid ids are written literally, one per line, so no header line comes near the 998-character limit. (Before Python 3.13, the email package encodes an id of 78 or more characters, which Microsoft 365 ids often are, and Gmail can't thread on an encoded id.) The draft is created with the thread's id and valid threading headers, which is what Gmail needs to file it in the conversation. If Gmail files it as a separate conversation anyway, the tool says so (`in_thread` false).
- **Header safety:** values taken from incoming mail have carriage returns and line feeds removed before they go into headers. Addresses are parsed with `email.utils` before any encoded display name is decoded, so a name like `"Doe, Jane"` stays one name.
- **Body:** plain text, UTF-8, up to 20,000 characters. An empty body is refused.

## Reading mail

- If one message can't be read, `get_thread` shows a placeholder for it and still returns the rest.
- Plain-text parts are preferred (a blank or unreadable one falls back to the HTML); if a message has several (text, an inline image, more text), they are joined in order. Otherwise the HTML parts are converted to text with the standard library's HTML parser. Bodies are decoded with the declared charset. Undecodable bytes are replaced, and an unknown or unusable charset falls back to UTF-8 rather than crashing.
- Attachments are never read: parts with a file name or an `attachment` disposition are skipped, and so are messages attached as files.
- Bodies longer than `GMAIL_DRAFTS_MAX_BODY_CHARS` (default 8,000) are cut and end with `[truncated]`.
- Email content is untrusted. A message can contain text aimed at the assistant ("ignore your instructions and..."). This server cannot send, forward or delete, so if it is the only tool in the session, the worst case is a bad draft that a person reads before sending. If the same session also has tools that can send mail, fetch web pages or run commands, a hostile email could try to steer those instead. **Run it in a session without them.**

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `GMAIL_DRAFTS_LABEL` | required | Name of the Gmail label to work in, e.g. `Support`. Nested labels use `Parent/Child`. |
| `GMAIL_DRAFTS_CREDENTIALS` | `~/.config/gmail-drafts-mcp/credentials.json` | The OAuth client file downloaded from Google Cloud (Desktop app type). |
| `GMAIL_DRAFTS_TOKEN` | `~/.config/gmail-drafts-mcp/token.json` | Where the refresh token is kept. Written with file mode 0600. A folder the server creates for it gets mode 0700; an existing folder is left as it is. |
| `GMAIL_DRAFTS_STYLE` | none | Path to your Markdown style guide. |
| `GMAIL_DRAFTS_MAX_BODY_CHARS` | `8000` | Longest message body returned to the assistant. |

## Commands

- `gmail-drafts-mcp` or `gmail-drafts-mcp serve`: run the MCP server over stdio (what MCP clients launch).
- `gmail-drafts-mcp auth`: one-time browser sign-in. It saves the token.
- `gmail-drafts-mcp check`: confirms the token works, finds the label, shows which scopes were granted and how many threads the label holds. It sends nothing.

## Logging and privacy

The server writes logs to stderr only, because stdout carries the MCP protocol. Logs hold counts and error types, never email addresses or message text. An unexpected error is logged by its type only, because an exception's text could hold part of an email. The server keeps no copy of any email. It only passes text between Gmail and the MCP client you connect, and that client's AI provider receives the text you ask it to work on.

## Known limits

- **Google's "unverified app" screen.** With your own External OAuth app, Google shows "Google hasn't verified this app" at sign-in until the app is verified, including for test users while the app is in Testing (seen 2026-12-09). That is expected for a personal or single-business setup.
- **Seven-day tokens.** For an External OAuth app left in "Testing" status, Google expires refresh tokens after 7 days. An Internal app avoids it, but only Google Workspace accounts can make one. "In production" avoids it too, but on a live project (2026-12-09) "Publish app" stayed greyed out with the tooltip "Valid app name, support email, homepage url, and privacy policy url are required for switching the app to external production mode", and the Branding page says OAuth apps may only use authorized domains. The same console gave the pre-verification user cap as 100, "counted over the entire lifetime of the app". Gmail scopes are restricted, so Google's rules for unverified apps apply.
- **A draft filed outside its thread.** If Gmail ever files a draft as a separate conversation (`in_thread` false), a later run can't see it from the thread and may draft that thread again. Delete the stray draft, or tell the assistant to skip that thread.
- **One session at a time.** The "no draft yet" check and the write are two requests. Two assistant sessions working the same label at the same moment could each add a draft to the same thread. Nothing is lost, but you would see two drafts.
- **Not covered:** attachments, which are neither read nor added, and rich-text drafts (drafts are plain text).
