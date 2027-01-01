# AssetRealm

[中文](README.md) · **English**

AssetRealm is an infrastructure asset and service management platform for Proxmox VE. It connects a service catalog, workflow configuration, ticket processing, automated provisioning, and asset inventory to manage virtual machines from request and delivery through retirement and archival.

[Docker Hub](https://hub.docker.com/r/alrexone/assetrealm) · [Releases](https://github.com/SmallFlames/AssetRealm/releases) · [Issues](https://github.com/SmallFlames/AssetRealm/issues)

## Highlights

- **Self-service catalog** — Discover infrastructure services, request virtual machines or retirement, and follow the outcome in the ticket center.
- **Workflows and approval** — Configure service availability, approvers, and execution rules. Built-in services follow the state of their associated workflows.
- **Ticket-driven provisioning** — Match available templates and node resources, let an approver confirm the target source, node, storage, IP, and VMID, then track automated creation.
- **Lifecycle management** — Synchronize the asset inventory and verify SSH before delivery. Retirement covers shutdown, destruction, verification, IP release, and archival.
- **Traceable processing** — Persist ticket states, steps, and activity records. Exceptions move to manual handling with subsequent verification recorded.
- **Unified visibility** — Review PVE node resources, virtual machines, address space, availability, notifications, and audit records in one platform.

## Screenshots

<details open>
<summary><strong>Sign in</strong></summary>

![AssetRealm sign-in page](docs/images/login.png)

</details>

<details open>
<summary><strong>Overview and physical nodes</strong></summary>

![Infrastructure and resource overview](docs/images/overview.png)

![Physical node resources and watched storage pools](docs/images/physical-hosts.png)

</details>

<details>
<summary><strong>Virtual machine inventory</strong></summary>

![Virtual machine inventory](docs/images/inventory.png)

</details>

<details open>
<summary><strong>Service catalog and self-service request</strong></summary>

Browse services and configure a VM request with a live summary of its specifications and ownership.

![Service catalog](docs/images/service-catalog.png)

![Virtual machine request and live summary](docs/images/vm-application.png)

</details>

<details open>
<summary><strong>Ticket processing and VM delivery</strong></summary>

Follow ticket status, execution progress, and activity. Delivery details bring together allocation, inventory sync, and SSH verification.

![Ticket center](docs/images/tickets.png)

![Completed virtual machine delivery](docs/images/delivery.png)

</details>

<details>
<summary><strong>Workflow configuration</strong></summary>

![Virtual machine creation workflow](docs/images/workflows.png)

</details>

<details>
<summary><strong>Address discovery and IP pools</strong></summary>

![Address discovery and available IP pools](docs/images/network.png)

</details>

<details>
<summary><strong>Audit log</strong></summary>

![Audit log](docs/images/audit.png)

</details>

<details>
<summary><strong>Retirement records</strong></summary>

![Pending and completed retirement records](docs/images/recycle.png)

</details>

<details>
<summary><strong>Notification center</strong></summary>

![Notification center](docs/images/notifications.png)

</details>

## Quick start with Docker

The image repository is [alrexone/assetrealm](https://hub.docker.com/r/alrexone/assetrealm). Examples use Docker and a POSIX shell. Replace the example passwords, email address, and database connection details before use.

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

After sign-in, the platform checks [GitHub Releases](https://github.com/SmallFlames/AssetRealm/releases/latest) and shows available updates in the sidebar. The API process caches results for six hours and retries after 15 minutes on a network error. It recognizes stable releases using `1.2.3` or `v1.2.3` tags and does not install updates automatically. Set `ASSETREALM_UPDATE_CHECK=0` and restart the API to disable checks.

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

## Development roadmap

1. **Workspace** — Provide quick access to frequently used services and connections to assets.
2. **Access management** — Extend role-based access control (RBAC) and add data-scope controls for more granular authorization.

## License

Original AssetRealm source code is licensed under the [GNU Affero General Public License v3.0 only](LICENSE). Third-party components retain their respective licenses; see [NOTICE](NOTICE).

The AGPL permits commercial use. Distribution of modified versions and making modified versions available to users over a network are subject to the license's corresponding-source requirements.
