# AESP Browser Recon

A configuration-only MCP bundle that connects the Playwright MCP server to this profile.

## What it is for

Reverse-engineering a provider's web API needs the *same* requests a browser sends: the token the
page embeds, the header order, the payload envelope, the cookies, and the sequence of calls behind
one button press. This bundle gives the agent a headless Chromium it can drive, plus network
observation, so those requests are recorded from the real application instead of guessed.

## What it is not

- No provider logic, no credentials, no automation of any account flow. It only observes.
- The browser runs headless, isolated (fresh profile per session), and writes artifacts under
  `.recon/browser`, which is git-ignored.

## Configuration

`cordis.patch.yml` inserts `@deepseek-ai/dsh-mcp-client` with `transport: stdio`, running
`npx -y @playwright/mcp@latest --headless --isolated --caps=core,network`.

Tool names appear as `mcp__browser__*` once the profile reloads.

## Removing it

Disable or remove the bundle in **Plugins**; nothing outside the profile changes.
