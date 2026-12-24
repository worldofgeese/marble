---
status: accepted
---

# Hexagonal Architecture for `marble_core`

Marble's automation grew past 20,000 lines across ~50 flat scripts in `marble/city/assets/`, with business rules interleaved directly with SSH, HTTP, filesystem secret reads, and Gas City CLI calls. We adopted a Hexagonal Architecture (`marble_core/{domain,ports,adapters,app}`) with an AST-enforced zero-I/O boundary test (`test_hex_boundaries.py`), migrating existing monoliths incrementally via a strangler-fig pattern rather than a big-bang rewrite.

## Considered Options

- **Big-bang rewrite into a single Python package**: high regression risk across 1,500+ existing tests and live Gas City orders; stalls ongoing autonomous maintenance.
- **Flat utility modules (`lib/`)**: shares helpers without preventing I/O leakage back into policy logic, allowing the monolith spiral to resume.
- **Hexagonal `marble_core` + AST fitness test (chosen)**: `domain/` and `ports/` cannot import `os`, `pathlib`, `subprocess`, `socket`, `urllib`, `http`, `ssl`, `shutil`, `tempfile`, or `ftplib`. Existing `steps/*.py` remain thin Gas City composition roots that delegate to `marble_core` as each subsystem is touched.

## Consequences

- Any PR that imports an I/O module inside `marble_core/domain/` or `marble_core/ports/` fails `test_hex_boundaries.py` immediately.
- Domain rules (tiered model selection, Porkbun spend guardrails, Tailnet peer filtering, change classification, backup restore checks, report deduplication) run in milliseconds with in-memory fakes (`marble_core/adapters/fakes.py`) and zero network or container dependencies.
- Legacy scripts outside `marble_core/` remain untouched until modified or explicitly scheduled for extraction, preserving 100% compatibility with existing Gas City orders and tests.
