# Neo4j Community Metrics Exporter

A FastAPI service that scrapes Neo4j APOC procedures and exposes the data both as a Prometheus text-format scrape endpoint and as a JSON diagnostics endpoint.

## Endpoints

* **`GET /metrics`** – Prometheus text-format (0.0.4) scrape target
* **`GET /running-queries`** – Active transactions via `SHOW TRANSACTIONS`
* **`GET /health`** – Liveness / connectivity probe

## APOC Sources Used

* `CALL apoc.monitor.tx()` → transaction counters & gauges
* `CALL apoc.metrics.storage(null)` → disk / storage metrics
* `CALL apoc.monitor.store()` → per-store file sizes

---

## 1. Prerequisites

* Python 3.8+ installed
* Neo4j database with APOC plugin installed
* Access to a terminal with `sudo` privileges (for service setup)

## 2. Installation & Local Setup

First, create a dedicated directory for the exporter and set up a Python virtual environment to isolate the dependencies.

```bash
# Create directory structure
sudo mkdir -p /opt/neo4j-exporter
cd /opt/neo4j-exporter

# Copy your script (main.py) and .env file into this directory
# cp /path/to/your/main.py .
# cp /path/to/your/.env .

# Create a virtual environment
sudo python3 -m venv venv

# Install dependencies within the virtual environment
sudo ./venv/bin/pip install fastapi uvicorn neo4j python-dotenv
```

---

## 3. Configuring Environment Variables

Create a `.env` file in `/opt/neo4j-exporter/.env` to configure the Neo4j connection details and API server settings.

Since this file contains sensitive credentials (the Neo4j database password), ensure it is properly secured:

```bash
# Create the environment file
sudo nano /opt/neo4j-exporter/.env
```

Add the following environment variables (adjust values to match your environment):

```ini
NEO4J_URI=bolt://localhost:7687
NEO4J_USER=neo4j
NEO4J_PASSWORD=your_secure_password
NEO4J_DATABASE=neo4j
APP_HOST=0.0.0.0
APP_PORT=8000
```

Secure the permissions on the `.env` file so only the dedicated system user (created in the next step) can read it:

```bash
# Create the user first (see next step) then run:
# sudo chmod 600 /opt/neo4j-exporter/.env
# sudo chown neo4j-exporter:neo4j-exporter /opt/neo4j-exporter/.env
```

---

## 4. Setting up as a Linux Systemd Service

Setting up the exporter as a systemd service ensures that it runs continuously in the background, starts automatically at boot, and restarts if it crashes.

### Step 4.1: Create a Dedicated System User

For security best practices, run the service under a dedicated, non-privileged system user rather than as `root`.

```bash
# Create a system user and group with no login shell
sudo useradd -r -s /bin/false neo4j-exporter

# Transfer ownership of the application directory to the new user
sudo chown -R neo4j-exporter:neo4j-exporter /opt/neo4j-exporter
```

Now, secure the `.env` file containing the credentials:

```bash
sudo chmod 600 /opt/neo4j-exporter/.env
sudo chown neo4j-exporter:neo4j-exporter /opt/neo4j-exporter/.env
```

### Step 4.2: Create the Service Unit File

Create a new service file under `/etc/systemd/system/neo4j-exporter.service`:

```bash
sudo nano /etc/systemd/system/neo4j-exporter.service
```

Paste the following systemd service configuration:

```ini
[Unit]
Description=Neo4j Community Metrics Exporter Service
After=network.target neo4j.service

[Service]
Type=simple
User=neo4j-exporter
Group=neo4j-exporter
WorkingDirectory=/opt/neo4j-exporter
EnvironmentFile=/opt/neo4j-exporter/.env
ExecStart=/opt/neo4j-exporter/venv/bin/python main.py
Restart=always
RestartSec=5

# Security sandboxing (recommended)
ProtectSystem=full
ProtectHome=true
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
```

### Step 4.3: Enable and Start the Service

Reload systemd to recognize the new unit, enable the service to start on boot, and start it immediately:

```bash
# Reload systemd manager configuration
sudo systemctl daemon-reload

# Enable service to start on boot
sudo systemctl enable neo4j-exporter

# Start the service
sudo systemctl start neo4j-exporter
```

### Step 4.4: Verify Service Status and Logs

Ensure the service is active and running:

```bash
sudo systemctl status neo4j-exporter
```

To view live application logs, use `journalctl`:

```bash
sudo journalctl -u neo4j-exporter -f -n 50
```

---

## 5. Adding to Prometheus Scraping Configuration

To start gathering metrics, add the exporter as a target in your Prometheus configuration file (usually located at `/etc/prometheus/prometheus.yml`).

### Step 5.1: Edit `prometheus.yml`

Open your Prometheus configuration file:

```bash
sudo nano /etc/prometheus/prometheus.yml
```

### Step 5.2: Add Scrape Job

Append the following scrape configuration under the `scrape_configs` section:

```yaml
scrape_configs:
  # ... existing scrape configurations ...

  - job_name: 'neo4j-exporter'
    scrape_interval: 15s  # Adjust the interval to match your ingestion needs
    metrics_path: /metrics
    static_configs:
      - targets: ['localhost:8000']
        labels:
          environment: 'production'  # Optional custom labels
```

*Note: Replace `localhost` with the server's IP address or hostname if Prometheus is running on a different system than the Neo4j exporter.*

### Step 5.3: Apply the Configuration

Reload or restart Prometheus to apply the changes.

* **Using curl (if lifecycle API is enabled on Prometheus):**
  ```bash
  curl -X POST http://localhost:9090/-/reload
  ```
* **Using systemd:**
  ```bash
  sudo systemctl restart prometheus
  ```

---

## 6. Verifying Metrics Ingestion

1. **Verify Endpoint Response:** Check if the exporter is serving metrics using `curl`:
   ```bash
   curl http://localhost:8000/metrics
   ```
2. **Check Prometheus Targets UI:** Navigate to `http://localhost:9090/targets` in your browser. The `neo4j-exporter` target status should display as **UP**.
3. **Query Metrics:** In the Prometheus graph/query page, search for any of the exposed metrics, such as:
   * `neo4j_transactions_open`
   * `neo4j_storage_bytes`
   * `neo4j_store_size_bytes`
