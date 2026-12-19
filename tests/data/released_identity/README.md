# Released identity reader

`identity-2.1.5.py.txt` is `src/httk/core/identity.py` of the released
*httk-core* 2.1.5 (tag `v2.1.5`, commit `14b4977a`), byte for byte
(`git show v2.1.5:src/httk/core/identity.py`, SHA-256
`ce04e3de8b1d0a8483a78cd6b90f700766e9a1b0136140ed23695eb5a375b4cc`).

`tests/module/test_identity_rings.py` loads it as a separate module and runs it
against a config home that the current key-ring commands (`rekey`, `use-key`,
`add-key`, `remove-key`) changed, with Ed25519 and composite default keys and
several identities, so a released installation sharing that config home keeps
working.
