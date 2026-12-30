---
name: init
description: Scaffold repository-owned Byte Stack assets when the user asks to initialize Byte Stack in the current Git worktree.
disable-model-invocation: true
---

# Initialize Byte Stack

From the target checkout, run `sh "<bmode directory>/bin/launch.sh" byte-stack init`, where `<bmode directory>` is the installed `bmode` skill beside this one. Report its output. If `bmode` is not installed, run `byte-stack init` from `PATH`, or tell the user to install `bmode`. Existing directories, files and permissions belong to the user. Initialization is explicit and can be repeated after adding or editing assets.
