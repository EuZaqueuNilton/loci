# Contributing

```bash
uv sync
uv run python -m unittest discover -s tests
uv run python eval/run_eval.py
```

Both commands must pass. Tests use throwaway folders and never touch your store or client configs.

- **No personal data.** Examples, tests, and evaluation cases use fictional projects. Keep cases about
  your own store outside the repository and run them with `--root` and `--queries`.
- **New client:** add an entry to `BUILTIN_CLIENTS` in `src/loci/clients.py` and a case in
  `tests/test_setup.py`. Link the client's documentation for its config and hook format in the pull request.
- **New language:** extend `src/loci/lang.py` and `src/loci/aliases.py`, with tests for contradictions and noise.
- **Retrieval changes:** add an evaluation case that fails before your change.
