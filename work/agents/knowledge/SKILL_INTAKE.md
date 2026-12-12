# Skill intake — four gates before anyone uses a skill, repository, package or MCP server

Applies to every link that could end up in an agent's context or in the product.

0. **Record the link** the same turn (a TODO row). Nothing is cloned, installed or named in a brief yet.
1. **Analysis** — an isolated read-only Worker reads it as data ([UNTRUSTED_CONTENT](UNTRUSTED_CONTENT.md)), runs nothing,
   and reports provenance (licence, activity), every file with a hash, red flags, what each part does and needs, and a verdict
   SAFE / SAFE-WITH-EDITS / REJECT.
2. **Acceptance** — the Producer re-checks the decisive claims; a reviewer of another model family reads the analysis.
3. **Mapping** — vendor the text with `SOURCE.md` (URL, full commit, licence, hashes, what was cut); say which page now owns
   each function.
4. **Use** — only the pinned commit or exact version; a newer version is a new link and passes gate 1 for the difference.

Third-party skills stay outside this repository unless their licence allows shipping them.
