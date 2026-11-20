---
title: Contributing
---

## Development setup

Python 3.14 is the pinned development interpreter (`.python-version`); CI runs
the suite on 3.13 and 3.14, so a change that only passes on one of them is
not yet proven. Install the LIGHT dependencies only — the heavy OCR extras
(`ocr`, `surya`, `mineru`) pull PyTorch from the CUDA index, which is dead
weight on a host without a GPU:

```bash
# Clone the repository
git clone https://github.com/jr2804/parsecraft.git
cd parsecraft

# Install dependencies (light extras only)
mise run dev

# Install mise tasks
mise install
```

## Running tests

```bash
mise test
```

## Code quality

```bash
mise lint         # ruff check
mise typecheck    # ty check
mise spell        # codespell
mise format       # ruff format + isort + pyreorder
mise format-check # verify the tree is canonical (what CI runs)
```

## Pull requests

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/amazing-feature`)
3. Commit your changes (`git commit -m 'Add amazing feature'`)
4. Push to the branch (`git push origin feature/amazing-feature`)
5. Open a Pull Request
