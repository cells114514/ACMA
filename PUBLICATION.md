# Public source snapshot

- This is a fresh source-only repository, without the original development history.
- Only tracked application source, synthetic tests, web/desktop source and documented examples are selected.
- Local configs, state, key material, model data, screenshots and VM files are not selected. Examples use fictional identities and preserve mock subnet relationships.
- Initial checks include secret-pattern scanning and exact local comparison against the currently configured API credential and protected credential blob. Results are recorded as metadata only; values are never printed or sent to a scanning service.
- A clean scan is not a proof that arbitrary future commits are safe. Review changes before every push. Never commit generated workspace.json, node_modules, desktop binaries, .env, *.local.*, runtime or artifacts.
- The Electron single-instance behavior was manually confirmed by the project owner; offline UAC flow still needs environment-specific testing.
- The general command and durable Shell paths were tested in the original fixed environment; independent deployments must repeat acceptance.
- The software license for the overall agent has not been selected for this first source preview. Existing third-party licenses and the separate controller MIT license retain their own scope.
