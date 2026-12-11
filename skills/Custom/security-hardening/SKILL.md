---
name: security-hardening
description: "Apply implementation-time security hardening for trust-boundary threat modeling, derived-path destructive checks, SSRF DNS and redirect controls, and lockfile install-script gating. Use when writing code that crosses privilege boundaries, deletes or overwrites derived paths, fetches remote URLs, or changes dependencies. Not for diff security review (use `review-team` and its security-abuse reviewer) or boundary input validation (use `principle-boundary-discipline`)."
---

# Security hardening

Apply these four controls when you write code that crosses trust boundaries, modifies derived paths, fetches remote URLs, or changes dependencies.

For untrusted web pages, fetched documentation, and prompt-injection rules, follow [Untrusted external content boundaries](../../../plugins/byte-stack/skills/bmode/references/untrusted-content.md).

## Model trust boundaries before coding

Before you write code that handles external input, credentials, or elevated permissions, complete these steps:

1. List every entry point where untrusted data enters the component. Note each privilege or tenant boundary the data crosses.
2. List every sensitive sink the code reaches, such as the filesystem, subprocesses, outbound network calls, databases, and secret stores.
3. Name each concrete abuse path at those crossings, such as unauthorized access, confused-deputy calls, path traversal, injection, SSRF, and secret leaks.
4. Define the check that blocks each abuse path. Pick one enforcement point where the code rejects invalid requests and fails closed.

Enforce each boundary check at that point instead of relying on caller conventions or downstream guards.

## Guard derived-path destructive operations

Before code deletes, truncates, moves, or overwrites a path derived from arguments, config, workspace names, or temp directories, run these checks in order:

1. Reject empty paths, null bytes, and parent-directory traversal segments (`..`) before you resolve the path.
2. Resolve symlinks on both the allowlisted root and the target path with canonical resolution, such as `realpath`. If the target does not exist yet, resolve its deepest existing ancestor and join the remaining segments.
3. Compare path segments to verify that the resolved target stays inside the resolved allowlisted root. A raw string prefix check allows `/tmp/app-evil` to match `/tmp/app`.
4. Enforce a minimum path depth below the allowlisted root. Reject the root itself, `/`, `$HOME`, and shallow parent directories.
5. Require ownership evidence before the code deletes or overwrites existing data. Accept a run-owned marker file, a recorded manifest entry, or verified creator metadata.

If any check fails, abort the operation, leave the filesystem untouched, and return an error.

## Block SSRF on outbound requests

When server-side code fetches a URL from user input, a webhook, a callback, or an external payload, apply these controls:

1. Allow only explicit schemes, `https` by default or `http` when a target requires plaintext. Reject embedded credentials, empty hosts, and non-allowlisted ports.
2. Resolve DNS for both `A` and `AAAA` records before you open a connection. Inspect every returned IP address, including IPv4-mapped IPv6 addresses in `::ffff:0:0/96`.
3. Deny non-public addresses on every resolved IP. Block loopback (`127.0.0.0/8`, `::1`), private (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `fc00::/7`), and link-local or metadata (`169.254.0.0/16`, `fe80::/10`, `169.254.169.254`, `fd00:ec2::254`) ranges. Also block carrier-grade NAT (`100.64.0.0/10`), unspecified (`0.0.0.0/8`, `::`), and multicast (`224.0.0.0/4`, `ff00::/8`) ranges.
4. Pin the outbound socket to the checked IP address with a custom dialer or lookup hook. Keep the original hostname for TLS SNI and the `Host` header so DNS rebinding cannot redirect the connection.
5. Disable automatic HTTP redirects by default. If the feature requires redirects, cap the hop count and rerun all scheme, DNS, IP, and pinning checks on every hop.

## Gate lockfiles and dependency install scripts

When you add, upgrade, or install dependencies, apply these controls:

1. Install from a committed lockfile in locked mode, such as `npm ci`, `pnpm install --frozen-lockfile`, `uv sync --frozen`, or `cargo build --locked`.
2. Review the full lockfile diff before you commit. Inspect every new transitive package, unexpected registry URL, tarball host change, and altered or missing integrity hash.
3. Keep dependency install scripts off by default, for example with `npm ci --ignore-scripts`, `pnpm config set ignore-scripts true`, or `pip install --only-binary=:all:`.
4. Enable install scripts only for explicitly allowlisted packages after you read each script's source code. Never enable install scripts globally to clear a build warning.
