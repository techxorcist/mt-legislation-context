# Security

## What this covers

- The code in this repository: the scraper and pipeline (`pipeline/`), the MCP
  server (`mcp_server/`, `deploy/`) and the GitHub Actions workflows.
- The hosted server at `mt-legislation-mcp.fly.dev`.

Only the `main` branch is supported. There are no versioned releases: fixes
land on `main` and are deployed from there.

## Reporting a vulnerability

Please report privately. Do not open a public issue.

1. Use **Report a vulnerability** on this repository's Security tab.
2. If you cannot use that, write to support@techxorcist.net.

Say what you found, how to reproduce it, and what someone could do with it.
This project has one maintainer. Reports are read as soon as the maintainer
can.

Never post an access token, or a URL that contains one (`/t/<token>/...`), in
an issue or a pull request, and leave it out of a report too. If a token has
leaked, say which client name it belongs to and it will be replaced.

## In scope

- Getting data onto `main`, into the published database or into server answers
  by any route other than the pipeline.
- Making the server report data as more current than it is.
- Reading or using someone else's access token, or getting past the server's
  authentication.
- Getting a workflow to run code, or use its token, in a way it was not written
  to.
- Making the server or the scraper send requests somewhere they should not.

## Out of scope

- The Montana Legislature's own services (`api.legmt.gov`, `bills.legmt.gov`).
  Report problems there to the Legislature.
- Wrong data. A record that does not match the Legislature's is a data error,
  not a vulnerability: use the **Data accuracy report** issue form.
- Load testing or denial of service against the hosted server. It is one small
  machine.
- Findings that need a valid access token and affect only that token's own
  requests.

## Testing

Test against your own copy where you can; the server runs locally from this
repository. Do not scan or load the hosted server, and do not run automated
tools against the Legislature's API under this project's name.
