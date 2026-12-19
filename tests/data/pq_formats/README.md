# Signed-format golden fixtures (seal v2, manifest v3, export v3)

Produced on December 18 2026 by *httk-core* with the post-quantum signature
formats, and regenerated on December 19 2026, before any release, when the
`httk-export` version 3 signature moved its domain tag inside the SHAKE256
digest and the default manifest exclusions gained the temporary names of the
anchor's atomic writes (the composite fixtures then got a fresh test key). They
pin the formats that version writes, so every later *httk-core* must keep
verifying them (`tests/module/test_signed_formats.py`).

| File | Content |
|---|---|
| `ed25519_project.zip` | A tiny project tree (`README.txt`, `data/a.txt`, the anchor without its seed) with its `httk-project-manifest` version 3 and its `httk-seal` version 2 project seal, signed by the project key and the identity key below. Byte-pinned: the test rebuilds it and compares the manifest and seal bytes. |
| `ed25519_export_v3.zip` | The `httk-export` version 3 redistribution of that tree, byte-pinned the same way. |
| `composite_project.zip` | The same tree with a random, **test-only** `mldsa87-ed448-shake256` project key (seed not included); the seal is signed by that key and the Ed25519 identity key (mixed signers). Verify-only: composite signatures are randomized. |
| `composite_export_v3.zip` | The version 3 export of the composite tree. Verify-only. |

All Ed25519 keys are fixed **test-only** seeds, the same as in
`tests/data/legacy_formats`, so these signatures are deterministic:

- project key seed `bytes(range(32))`, public key
  `ed25519:A6EHv/POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg=`;
- identity key seed `bytes(range(32, 64))`, public key
  `ed25519:Kay64UG8yvCyLhqU000LxzYeUm0L/hLIl5S8kyKWbdc=`.

The project ids are `00000000-0000-4000-8000-000000000002` (Ed25519) and
`00000000-0000-4000-8000-000000000003` (composite), and the seals' `created_at`
is `2026-12-18T00:00:00Z`. The generator called `initialize_project` with
`uuid.uuid4` and the project-key generator replaced by those values, wrote the
two files, then called `create_manifest`, `seal_project` with explicit
`project` and `identity` keys and the seal clock replaced, and `export_project`;
`_regenerate_ed25519_fixture` in the test repeats it exactly.
