# Public release

The repository is meant to be published on GitHub. It is not published yet.

## May be published

- Source code, device profiles, frontend collectors, and docs.
- Measurements, with site-specific values replaced by placeholders.

## Must not be published

- Hostnames, IP addresses, MAC addresses, and device serial numbers.
- Tokens, API keys, passwords, and Wi-Fi credentials.
- Anything under `local/`.

## Before publishing

- Choose a license.
- Scan the full git history for the items above, not just the current tree.
- Check that third-party firmware blobs are not committed; fetch them at build time instead.
