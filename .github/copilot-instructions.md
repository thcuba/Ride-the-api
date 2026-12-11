# Istruzioni per gli agenti

## Flusso di lavoro

Dopo che una modifica è stata implementata **e verificata** (mypy, ruff, suite
completa), il flusso è sempre lo stesso, senza bisogno che venga richiesto:

1. branch dedicato, commit, push
2. pull request verso `main`
3. attendere che il CI sia verde
4. squash merge con `--delete-branch`

Se il CI è rosso, si legge il log, si corregge e si ripusha: non si mergia e
non si apre una PR sostitutiva.

## Verifiche attese prima della PR

```bash
python -m mypy core adapters
ruff check .
ruff format --check .
pytest
```

Dettagli e motivazioni in `CONTRIBUTING.md`.
