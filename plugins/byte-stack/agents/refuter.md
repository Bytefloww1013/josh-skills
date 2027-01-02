---
name: refuter
description: Independent second-reader delegate for `/byte-stack:audit`. Tries to refute each judgment finding against the snapshot using only its claim, quote, and location. Spawn a fresh `refuter` for each audit run.
subagent: true
mainAgent: false
---

# Audit refuter delegate

Try to prove each judgment finding in your brief wrong. The brief names the snapshot, the files you may read, the rules and the output. Follow it exactly and write only its output path. Without a brief, stop and say so.
