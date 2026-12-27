# AssetRealm

[中文](README.md) · **English**

AssetRealm is an enterprise asset management platform for Proxmox VE virtual machines and physical nodes. It brings together inventory, resource visibility, network address management, notifications, asset retirement, and audit records to make asset status and ownership easier to track.

[Docker Hub](https://hub.docker.com/r/alrexone/assetrealm) · [Releases](https://github.com/SmallFlames/AssetRealm/releases) · [Issues](https://github.com/SmallFlames/AssetRealm/issues)

## Features

- **Asset inventory** — Synchronize PVE virtual machines, register assets manually, and manage owners, labels, and expiry dates.
- **Resources and availability** — Review physical-node resources, VM power and availability, and probe results.
- **Network management** — Plan subnets and addresses, scan address usage, and identify potential conflicts and unregistered addresses.
- **Notifications and workflows** — Track exceptions, expiry, and retirement through in-app notifications and email, with claiming and reminders.
- **Audit and access** — Record asset changes and operations, and manage access through users and teams.

## Screenshots

These images show the current development interface. The inventory uses fictional assets created in an isolated environment. The interface may change between versions.

<details open>
<summary>Sign in</summary>

![AssetRealm sign-in page](docs/images/login.png)

</details>

<details open>
<summary>Virtual machine inventory</summary>

![AssetRealm inventory with example assets](docs/images/inventory.png)

</details>

## Architecture

```mermaid
flowchart LR
    User["Browser"] --> Web
    subgraph Platform["AssetRealm"]
        Web["Nginx · Web interface"] --> API["FastAPI · Business API"]
        Scheduler["Scheduler"]
    end
    Scheduler <--> DB[("MySQL database")]
    API <--> DB
    API --> PVE["Proxmox VE API"]
    Scheduler --> PVE
    Scheduler --> Probe["Network and SSH probes"]
    Scheduler --> Mail["SMTP service"]
    API -. "Release checks" .-> GitHub["GitHub Releases"]
```

The full image runs MySQL in the same container. The slim image connects to an external MySQL server. The scheduler runs collection, probes, and notification delivery. Email and release checks require configuration or network access.

## Quick start with Docker

The image repository is [alrexone/assetrealm](https://hub.docker.com/r/alrexone/assetrealm). **The `1.0.1` and `1.0.1-slim` images below have not yet been published to Docker Hub**. The commands will work after publication. Examples use Docker and a POSIX shell. Replace the example passwords, email address, and database connection details before use.

### Full image with MySQL

```sh
docker run -d \
  --name assetrealm \
  --restart unless-stopped \
  -p 127.0.0.1:8088:80 \
  -v assetrealm-data:/data \
  -e ADMIN_PASSWORD='replace-with-a-strong-password' \
  -e ADMIN_EMAIL='admin@example.com' \
  alrexone/assetrealm:1.0.1
```

### Slim image with external MySQL

Prepare a MySQL 8.4 database and an account with initialization and migration privileges. Replace the connection values below.

```sh
docker run -d \
  --name assetrealm-slim \
  --restart unless-stopped \
  -p 127.0.0.1:8089:80 \
  -v assetrealm-slim-data:/data \
  -e ADMIN_PASSWORD='replace-with-a-strong-password' \
  -e ADMIN_EMAIL='admin@example.com' \
  -e DB_HOST='your-mysql-host' \
  -e DB_PORT='3306' \
  -e DB_NAME='assetrealm' \
  -e DB_USER='assetrealm' \
  -e DB_PASSWORD='replace-with-a-database-password' \
  alrexone/assetrealm:1.0.1-slim
```

Open [localhost:8088](http://localhost:8088) for the full image or [localhost:8089](http://localhost:8089) for the slim image. The initial administrator is `admin`; `ADMIN_PASSWORD` sets its password when the account is first created. Initialization can take a few minutes. Follow progress with `docker logs -f assetrealm` or `docker logs -f assetrealm-slim`. The examples bind to localhost. Adjust the port binding and access controls if remote access is required.

For the full image, back up the `/data` volume as a whole. It contains the database, database credentials, and application keys. For the slim image, the volume contains application keys, and the external database needs a separate backup. Before connecting an existing database, back up the database and keys and review migrations, schedules, and email settings. Changing environment variables does not reset an existing administrator password.

## Release checks

Builds containing the release-check feature check [GitHub Releases](https://github.com/SmallFlames/AssetRealm/releases/latest) after sign-in and show available updates in the sidebar. The existing local 1.0.1 images were built before this feature was added and need rebuilding to include it. The API process caches results for six hours and retries after 15 minutes on a network error. It recognizes stable releases using `1.2.3` or `v1.2.3` tags and does not install updates automatically. Set `ASSETREALM_UPDATE_CHECK=0` and restart the API to disable checks.

## Development and tests

Use Python 3.12 and MySQL 8.4. Prepare a separate database, then run:

```sh
cd backend
python -m venv .venv
# Activate the virtual environment
pip install -r requirements.txt
cp .env.example .env
# Edit .env with the database, ADMIN_PASSWORD, JWT_SECRET, and PVE_ENC_KEY
python -m app.main
```

Start the scheduler from the `backend` directory in a second terminal with `python -m app.scheduler`. The API listens on `127.0.0.1:8000` by default, with a health check at `/api/health`. First startup initializes the database schema. Persist the keys and back them up separately from the database. Generate a PVE encryption key with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.

Run the tests from `backend` with `python -m unittest discover -s tools -p 'test_*.py'`.
