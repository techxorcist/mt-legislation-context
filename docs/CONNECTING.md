# Connecting to the Montana Legislation server

This server gives an AI assistant such as Claude or ChatGPT read access to
the Montana Legislature's public record: bills, bill drafts, actions, votes,
bill text, legislators and committees, from the 1999 session to the current
one. Once it is connected you ask questions in plain English and the
assistant looks the answers up.

It only reads, and it only knows what the Legislature has published. It has
no text for a bill draft that has not been introduced yet, and no record of
how individual members voted in older sessions (see
[What's inside](#whats-inside)).

No technical background needed. Setup takes about two minutes.

## What you need

Two things, provided by whoever invited you (contact:
support@techxorcist.net):

1. **The server address:** `https://mt-legislation-mcp.fly.dev/mcp`
2. **Your access token** — a long string of letters and numbers that is
   yours alone. Treat it like a password: don't share it, don't post it
   anywhere public. If it ever leaks, tell us and we'll issue a new one.

Every assistant needs the same two things; how you enter them depends on the
assistant. Where it lets you set request headers, the address goes in as the
connector's URL and the token goes in a header named `Authorization` whose
value is the word `Bearer`, one space, then the token. Where it doesn't, the
token goes inside the address itself. The steps below say which applies.

## Setup by client

### Claude (web, desktop app, and mobile)

Custom connectors added to your Claude account work everywhere you use
Claude — claude.ai in the browser, the Claude desktop app, and the mobile
apps. You only set this up once.

1. Go to [claude.ai](https://claude.ai) in your browser and sign in
   (any plan works — Free plans allow one connector).
2. Click your initials (bottom-left) → **Settings** → **Connectors**.
   (On Team/Enterprise plans, an Owner adds it under **Organization
   settings → Connectors** instead.)
3. Click **Add custom connector**.
4. In the URL field, paste:
   `https://mt-legislation-mcp.fly.dev/mcp`
5. Leave the OAuth fields (Client ID, Client Secret) **empty** — this server
   doesn't use OAuth, and Claude will fall back to the header below.
6. Find the **Request headers** section. Add a header:
   - Header name: `authorization`
   - Header value: `Bearer ` followed by your access token — for example
     `Bearer a1b2c3…` (note the single space after the word "Bearer").
7. Click **Add**.

That's it. Start a new chat, and you should see **mt-legislation** in the
tools menu (the sliders icon near the message box). Try the first question
under [Good first questions](#good-first-questions).

> **Don't see a "Request headers" section?** Some accounts only show OAuth
> fields — that option is still rolling out. There is a fallback that carries
> your token in the URL itself:
>
> `https://mt-legislation-mcp.fly.dev/t/YOUR_TOKEN/mcp`
>
> For example, if your token were `a1b2c3`, the URL would be
> `https://mt-legislation-mcp.fly.dev/t/a1b2c3/mcp`. Leave every other field,
> including the OAuth ones, empty.
>
> **Use this only if the header option genuinely isn't there.** A token in a
> URL is much easier to leak by accident than one in a header: URLs get saved
> in browser history and bookmarks, show up in screenshots and screen shares,
> and get pasted into support tickets. Tell us if you need this route and
> we'll issue you a token used for nothing else, so it can be revoked on its
> own.

### Claude Desktop only (if Request headers isn't available)

This route works today on any Claude Desktop install, but involves editing
a settings file. Ask a technical friend if it feels daunting.

1. Install [Node.js](https://nodejs.org) (the "LTS" download, default
   options).
2. In Claude Desktop: **Settings → Developer → Edit Config**. This opens a
   file called `claude_desktop_config.json`.
3. Replace its contents with this (or merge it in if you already have
   other servers), putting your real token in place of `YOUR_TOKEN`:

   ```json
   {
     "mcpServers": {
       "mt-legislation": {
         "command": "npx",
         "args": [
           "mcp-remote",
           "https://mt-legislation-mcp.fly.dev/mcp",
           "--header",
           "Authorization: Bearer YOUR_TOKEN"
         ]
       }
     }
   }
   ```

4. Save the file and fully quit and reopen Claude Desktop.

### Claude Code (for technical users)

```sh
claude mcp add --transport http mt-legislation \
  https://mt-legislation-mcp.fly.dev/mcp \
  --header "Authorization: Bearer YOUR_TOKEN"
```

### ChatGPT

Follow OpenAI's own instructions for adding a custom MCP server:
<https://developers.openai.com/api/docs/guides/custom-mcp-server>

In step 3, under **Server URL**, enter the address with your token in it:

`https://mt-legislation-mcp.fly.dev/t/YOUR_TOKEN/mcp`

For example, if your token were `a1b2c3`, the URL would be
`https://mt-legislation-mcp.fly.dev/t/a1b2c3/mcp`.

**Your token is part of this URL, so treat the whole URL like a password.** A
token in a URL is much easier to leak by accident than one in a header: URLs
get saved in browser history and bookmarks, show up in screenshots and screen
shares, and get pasted into support tickets. For this route we issue a token
used for nothing else, so it can be revoked on its own; if you were given a
token for another assistant, ask for a separate one for ChatGPT.

## What's inside

- **Bills and their full action histories** for every session from 1999 on,
  special sessions included.
- **Bill drafts.** Before a session and in its first weeks, most of what
  exists is a *draft request*: a legislator or agency has asked for a bill,
  and it has an "LC" number, a short title, subjects, a requester and a
  drafting status, but no bill number yet. **The server has no text for a
  draft until it is introduced as a bill**, and many draft titles are
  placeholders ("Generally revise ... laws") that say little about content.
  Each draft carries a link to its page on the Legislature's site, where any
  posted text is. The LC number stays with the item after introduction.
- **Bill text**, searchable, from the 2001 session on. Some attached
  documents, fiscal notes especially, are scanned images with no searchable
  text.
- **How each legislator voted**, plus committees, hearings and the member
  roster, for sessions the server has followed live: 2025 onward. A session
  shows no votes until votes have been taken in it. The state's archive
  system doesn't expose individual ballots for older sessions, so for those
  you get bills and their full action histories, but not how each member
  voted.
- **What changed recently.** The server checks the Legislature's system once
  a day between sessions and about every half hour on working days while a
  session is meeting, and keeps a log of what changed. It is a little behind
  the Legislature's own site, never ahead of it; ask your assistant how
  current its answer is and it can tell you when the data was last checked.

You don't need to learn the tools — just ask questions and your assistant
picks the right ones.

## Good first questions

Say which session you mean. If you don't, the assistant uses the newest
session that has introduced bills, which may not be the one you have in mind.

> *"Using the Montana legislation tools, list the sessions you have data for
> and what each one covers."*
>
> *"What happened to property tax relief bills in the 2025 session?"*
>
> *"How did the senator for SD 13 vote on SB 121 in the 2025 session?"*
>
> *"Show me the text of HB 2 from the 2025 session."*
>
> *"What bill drafts have been requested on water rights for the 2027
> session, and who requested them?"*
>
> *"What changed in the 2027 session since yesterday?"*

When you ask whether a bill exists on some subject, ask about **drafts as
well as bills**: early on, the answer is usually a draft.

## If something's not working

- **The assistant says it can't reach the server / "unauthorized":** your
  token is missing or mistyped. If you entered a header, its value must be
  the word `Bearer`, one space, then the whole token, nothing else. If your
  token is in the URL, it must sit between `/t/` and `/mcp` with nothing
  added. A trailing space or a line break pasted along with the token will
  also fail.
- **The connector was working and stopped:** your token was probably
  rotated. Contact support@techxorcist.net for a fresh one — and when you
  get it, **edit the existing connector (or delete and re-add it)**. A
  connector still holding the old token keeps retrying on its own and will
  never recover until you replace the token.
- **It says a bill or draft doesn't exist and you think it does:** check the
  session. Bill and LC numbers start over every session, so "HB 2" is a
  different bill in each one.
- **Answers seem out of date:** ask *"what's new since yesterday, and when
  was the data last checked?"* The assistant sometimes answers from an
  earlier point in the conversation instead of looking again.
- **The assistant doesn't seem to know about something new the server can
  do:** assistants read the server's tool list and usage notes when the
  connector is added, and may keep that copy. Try refreshing the connector,
  or removing it and adding it again.

Questions, problems, or want access for someone else:
**support@techxorcist.net**
