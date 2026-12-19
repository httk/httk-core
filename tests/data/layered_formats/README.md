# Signature-layer golden fixtures

Produced on December 19 2026 by the `httk-layered` version 1 codec
(`httk.core.project.layers`), over the released-format fixtures of
`../legacy_formats/legacy_project.zip`. They pin the layered framing, the
`covers` digest and the layer signing message byte for byte
(`tests/module/test_signature_layers.py` rebuilds them and compares).

All keys are the fixed **test-only** Ed25519 seeds of the legacy fixtures, so
the signatures are deterministic: the project key seed `bytes(range(32))` and
the `fixture` identity seed `bytes(range(32, 64))`. Every layer's `created_at`
is `2026-12-19T00:00:00Z`.

| File | Content |
|---|---|
| `legacy_seal_v1.layered` | The legacy `httk-seal` v1 project seal (`httk_project/seal.json`, byte for byte) with two layers: the first signed by the identity, the second by the project key and the identity. |
| `legacy_manifest_v2.layered` | The legacy `httk-project-manifest` v2 (`httk_project/manifest.jsonl.bz2`, byte for byte) with one layer signed by the project key. |

The generator read both files from the ZIP, replaced the layer clock with the
fixed value above, and appended each layer with `sign_layer`.
