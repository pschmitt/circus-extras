# Agent guidelines

## Circus stays stock

- Never fork, patch or vendor Circus. circus-extras runs against an unmodified
  Circus and uses only what it already offers: its HTTP API, its session
  cookies, and the files it writes (such as build logs).
- If a feature needs data that Circus does not expose, derive it here (for
  example by reading the logs), or leave the feature out. Do not change Circus
  for it.
- `docs/stock-circus-migration.md` lists the remaining dependencies on Circus
  behaviour. Keep it up to date when you add one.
- Direct database access is the exception: only for what the API cannot do,
  agreed with the user first, and listed under "Direct database access" in
  that document.
