# Security

## How square-order-forecast treats your data

- **Your Square token** is read from a hidden prompt in your own terminal or from the
  `SQUARE_ACCESS_TOKEN` environment variable. It is never accepted as a command-line option, printed, logged, or
  written to a file, and error messages never include it. Square's personal
  access token is full-access to your account, so keep it out of files, chats
  and issues; see [docs/square-setup.md](docs/square-setup.md).
- **Square is only read.** The client calls read endpoints only.
- **Your data stays on your machine.** Pulled data and plans are written to
  local CSV files. The only network traffic is to Square's HTTPS API in production or sandbox. There is no telemetry.
- `data/` and plan outputs are in `.gitignore` so they aren't committed by
  accident.

## Reporting a vulnerability

Please don't open a public issue for a security problem. Use GitHub's
**Report a vulnerability** button on this repository's Security tab to send a
private report. Include what you found and how to reproduce it, and never
include a real access token or real store data.

## If your token leaks

Replace it from the Credentials page of your application in the
[Square Developer Console](https://developer.squareup.com/apps), then set the
new one in your terminal.
