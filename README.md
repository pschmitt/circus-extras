<h1 align="center">circus-extras</h1>
<p align="center">A compact dashboard and autoscaler adapter for Circus CI.</p>

## Features

- **Build dashboard** shows recent runs, project history, workers,
  dependencies, live logs, and publishing status.
- **Autoscaler adapter** exposes ready demand and assigned jobs to rworker.
  Agents register with Circus directly. rworker owns VM creation and removal.
- **NixOS module** runs the service on loopback and loads tokens from files.

## Quick start

```sh
python3 -m circus_extras --circus-url https://circus.example.com \
  --api-key-file /run/credentials/circus-viewer
```

Open [the local dashboard](http://localhost:8900/). To make it available to
other users, put your authenticated reverse proxy in front of it.

## Documentation

| Topic | Description |
| --- | --- |
| [Deployment](docs/deployment.md) | NixOS service, API keys and rworker integration |
| [Stock Circus migration](docs/stock-circus-migration.md) | Compatibility checks and remaining scheduler dependencies |
