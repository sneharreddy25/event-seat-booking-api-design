# Seat booking API: 50 seats, 2-minute holds, no double booking

```bash
./scripts/run_all.sh                 # installs deps, starts Postgres+Redis, runs everything
REPEAT=3 ./scripts/run_all.sh        # what produced results/loadtest.json
```

Run the API yourself:

```bash
STORE=postgres uvicorn app.main:app --workers 4      # or sqlite | redis | memory (1 worker only)
```

```bash
curl -XPOST localhost:8000/holds -H 'content-type: application/json' -d '{"user_id":"alice","seat_id":7}'
```

```bash
curl -XPOST localhost:8000/holds/<hold_id>/confirm -H 'content-type: application/json' -d '{"user_id":"alice"}'
```

See **[REPORT.md](REPORT.md)** for design, scenarios, results and the proof argument, and
**[docs/architecture.md](docs/architecture.md)** for architecture, request-flow, lifecycle and
Azure diagrams, and **[docs/azure-deployment.md](docs/azure-deployment.md)** for the proposed
Azure deployment (not yet deployed).
