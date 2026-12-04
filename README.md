<p align="center">
  <img src="circus_extras/static/favicon.svg" width="160" alt="circus-extras logo: a clown face">
</p>

<h1 align="center">circus-extras</h1>
<p align="center">A compact dashboard and autoscaler adapter for Circus CI.</p>

<p align="center">
  <a href="https://build.brkn.lol/badge/circus-extras"><img src="https://build.brkn.lol/badge/circus-extras.svg" alt="circus"></a>
</p>

## Features

- **Build dashboard** shows each recent evaluation as a grid of its jobs
  (hover for details, click to tail the log; an amber corner marks a job
  that logged warnings), Circus totals, per-repository
  history with median duration and pass rate, workers and publishing status.
  It updates live over server-sent events and works on phones.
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
