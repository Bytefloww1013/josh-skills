---
name: security-hardening
description: "Apply implementation-time security hardening for trust-boundary threat modeling, derived-path destructive checks, SSRF DNS and redirect controls, and lockfile install-script gating. Use when writing code that crosses privilege boundaries, deletes or overwrites derived paths, fetches remote URLs, or changes dependencies. Not for diff security review (use `review-team` and its security-abuse reviewer) or boundary input validation (use `principle-boundary-discipline`)."
---

# Security hardening

Apply these four controls when you write code that crosses trust boundaries, deletes or overwrites derived paths, fetches remote URLs, or changes dependencies.

For untrusted web pages, fetched documentation, and prompt-injection rules, follow [Untrusted external content boundaries](../../../plugins/byte-stack/skills/bmode/references/untrusted-content.md). The link resolves only in a `josh-skills` checkout. In an installed copy of this skill, read `references/untrusted-content.md` in the `bmode` skill of the `byte-stack` plugin.

## Model trust boundaries before coding

Before you write code that handles external input, credentials, or elevated permissions, complete these steps:

1. List every entry point where untrusted data enters the component. Note each privilege or tenant boundary the data crosses.
2. List every sensitive sink the code reaches, such as the filesystem, subprocesses, outbound network calls, databases, and secret stores.
3. Name each concrete abuse path at those crossings, such as unauthorized access, confused-deputy calls, path traversal, injection, SSRF, and secret leaks.
4. Define the check that blocks each abuse path. Pick one enforcement point for each check, where the code rejects invalid requests and fails closed.

Enforce each check at its enforcement point instead of relying on caller conventions or downstream guards.

## Guard derived-path destructive operations

Before code deletes, truncates, moves, or overwrites a path derived from arguments, config, workspace names, or temp directories, run these checks in order:

1. Reject empty paths, null bytes, and parent-directory traversal segments (`..`) before you resolve the path.
2. Resolve symlinks on both the allowlisted root and the target path with canonical resolution, such as `realpath`. If the target does not exist yet, resolve its deepest existing ancestor and join the remaining segments.
3. Compare path segments to verify that the resolved target stays inside the resolved allowlisted root. A raw string prefix check allows `/tmp/app-evil` to match `/tmp/app`.
4. Enforce a minimum path depth below the allowlisted root. Reject the root itself, `/`, `$HOME`, and shallow parent directories.
5. Require ownership evidence before the code deletes or overwrites existing data. Accept a run-owned marker file, a recorded manifest entry, or verified creator metadata.
6. Run the operation on the resolved path, never on the original string. A process that can write inside the root can swap a directory for a symlink after the check. Where the platform allows it, open the root as a directory handle and run the operation relative to that handle without following symlinks, for example with `openat2` and `RESOLVE_BENEATH`, Go `os.Root`, or Python `shutil.rmtree` when `shutil.rmtree.avoids_symlink_attacks` is true. Never follow a symlink during a recursive delete.

If any check fails, abort the operation, leave the filesystem untouched, and return an error.

## Block SSRF on outbound requests

When server-side code fetches a URL from user input, a webhook, a callback, or an external payload, apply these controls:

1. Allow only explicit schemes, `https` by default or `http` when a target requires plaintext. Reject embedded credentials, empty hosts, and non-allowlisted ports.
2. Resolve the host once, for both `A` and `AAAA` records, before you open a connection. Check the addresses that the resolver returns, never the host string. `2130706433`, `0177.0.0.1`, `0x7f.1`, and `127.1` all resolve to `127.0.0.1`.
3. Convert each IPv4-mapped (`::ffff:0:0/96`), NAT64 (`64:ff9b::/96`), and 6to4 (`2002::/16`) address to the IPv4 address that it carries. Check both the IPv6 form and the IPv4 form.
4. Reject the request if any resolved address is not public. Deny loopback (`127.0.0.0/8`, `::1`), private (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `fc00::/7`), link-local and metadata (`169.254.0.0/16`, `fe80::/10`), carrier-grade NAT (`100.64.0.0/10`), unspecified (`0.0.0.0/8`, `::`), multicast (`224.0.0.0/4`, `ff00::/8`), and reserved (`192.0.0.0/24`, `198.18.0.0/15`, `240.0.0.0/4`, `fec0::/10`) ranges. This list is a minimum.
5. Connect to the checked address itself, with a custom dialer or lookup hook, so that a second DNS lookup cannot return a different address (DNS rebinding). Keep the original hostname for TLS SNI, certificate verification, and the `Host` header. Never turn certificate verification off to make the pinned connection work. If requests leave through an HTTP proxy, enforce the same deny list at the proxy, because the proxy resolves the name again.
6. Disable automatic HTTP redirects by default. If the feature requires redirects, cap the hop count and rerun all scheme, DNS, IP, and pinning checks on every hop.

## Gate lockfiles and dependency install scripts

When you add, upgrade, or install dependencies, apply these controls:

1. Install from a committed lockfile in locked mode, such as `npm ci`, `pnpm install --frozen-lockfile`, `yarn install --immutable`, `uv sync --locked`, or `cargo build --locked`.
2. Review the full lockfile diff before you commit. Inspect every new transitive package, unexpected registry URL, tarball host change, and altered or missing integrity hash.
3. Keep dependency install scripts blocked. Current npm and pnpm block them by default, so leave `dangerously-allow-all-scripts` and `dangerouslyAllowAllBuilds` unset. On an npm or pnpm version that still runs them, pass `--ignore-scripts` to the install command. In Yarn, keep `enableScripts: false` in `.yarnrc.yml`. For Python, use `pip install --only-binary=:all:` or `uv sync --no-build` so that no source distribution runs build code.
4. Enable install scripts only for a package whose script you have read, and only in the committed allowlist: `npm install-scripts approve <pkg>`, `allowBuilds` in `pnpm-workspace.yaml`, or `dependenciesMeta` in Yarn. Never enable install scripts for every package to clear a build warning.
