- **Queued jobs survive a new Redis container in production.** `production.yml` gave Redis no
  volume, so `docker compose down` or a newer `redis` image dropped every job that was
  waiting, such as documents to parse. Redis now saves to the volume
  `production_redis_data`.
  - **The first `up` with this version still replaces the container once.** Let the workers
    finish first, or take the jobs along. Before you update `production.yml`:
    ```bash
    docker compose -f production.yml stop
    docker compose -f production.yml cp redis:/data/dump.rdb ./dump.rdb
    ```
    and with the new file, before you start anything:
    ```bash
    docker compose -f production.yml create redis
    docker compose -f production.yml cp ./dump.rdb redis:/data/dump.rdb
    ```
  - **After you restore a database backup, empty Redis.** `down` no longer does. See "Where
    queued jobs are kept" in `docs/architecture/asynchronous-processing.md`.
  - Tests: `opencontractserver/tests/test_production_stack.py`, and
    `.github/workflows/production-stack.yml` replaces the container with a job in it.
