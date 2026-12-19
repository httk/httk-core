# Legacy signed-format golden fixtures

Produced on December 18 2026 by *httk-core* `a258488`, the last commit before
post-quantum signatures, from a pristine worktree of that commit. They pin the
formats that commit wrote, so every later *httk-core* must keep verifying them
unchanged (`tests/module/test_legacy_formats.py`).

All keys are fixed **test-only** Ed25519 seeds, so the signatures are
deterministic:

- project key seed `bytes(range(32))`, public key
  `ed25519:A6EHv/POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg=`;
- identity `fixture` (`Fixture Operator <fixture@example.org>`) seed
  `bytes(range(32, 64))`, public key
  `ed25519:Kay64UG8yvCyLhqU000LxzYeUm0L/hLIl5S8kyKWbdc=`.

The project id is `00000000-0000-4000-8000-000000000001` and the seal's
`created_at` is `2026-12-18T00:00:00Z`.

| File | Content |
|---|---|
| `legacy_project.zip` | A tiny project tree (`README.txt`, `data/a.txt`, the anchor, its seed) with its `httk-project-manifest` v2 (`httk_project/manifest.jsonl.bz2`) and its `httk-seal` v1 project seal (`httk_project/seal.json`, signed by the project key and the `fixture` identity). Extract it to verify; the ZIP keeps the empty `httk_project/remotes` directory. |
| `legacy_export_v2.zip` | The `httk-export` v2 redistribution of that tree. |
| `legacy_identity_document.json` | A document signed by the `fixture` identity with `sign_document` (Ed25519, `sha256("httk-identity-v2\0" ‖ body)`). |

The generator initialized the identity and project through the public API
with the seed generators, `uuid.uuid4` and the seal clock replaced by the fixed
values above, then called `create_manifest`, `seal_project`, `export_project`
and `sign_document`.
