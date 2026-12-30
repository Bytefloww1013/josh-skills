# byte-stack-release

`byte-stack-changelog` adds a merged pull request to `plugins/byte-stack/CHANGELOG.md`. The release script
`.github/scripts/byte_stack_release.py` builds and runs it. It is a tool of this repository: the plugin does not ship it,
and it is not published.

Run it from the checkout:

```bash
cargo run --locked -p byte-stack-release -- <pr> <version>
```

`--help` prints the options, the JSON of `parse` and the exit codes.
