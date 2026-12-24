# Marble

Marble is the Gas City factory that looks after Tao's homelab: `loving-kypris`,
`mother`, `paphos` and the Forgejo forge. It runs in the `marble` container on
`loving-kypris`.

This repository holds Marble's code under `marble/`. The homelab's state (the
Quadlet units, host scripts and service configs) stays in
[`kypris/openclaw-config`](https://paphos.hound-celsius.ts.net/kypris/openclaw-config).
The split is decided in ADR-0015 of that repository.

- `marble/Containerfile`: the factory image.
- `marble/city/`: the city: packs, formulas, orders, agents and step scripts.
- `marble/city/tests/`: the tests. Run them with
  `cd marble/city/tests && python3 -m unittest discover -s . -t .`.
