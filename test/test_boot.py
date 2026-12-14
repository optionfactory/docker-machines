"""Boot/integration tests: real entrypoints, readiness log lines, HTTP, running state."""

import base64
import json
import os
import smtplib
import subprocess
import time
import urllib.error
import urllib.request

import pytest

TOMCAT_PORT = 18084
CINNY_PORT = 18085
GRAFANA_PORT = 18086
TEMPO_PORT = 18087
TEMPO_OTLP_PORT = 18088
DEADSPOOL_SMTP_PORT = 18089
DEADSPOOL_HTTP_PORT = 18090
ENGINE = os.environ.get("CONTAINER_ENGINE", "docker")


def logs_of(cid):
    result = subprocess.run([ENGINE, "logs", cid], capture_output=True, text=True)
    return result.stdout + result.stderr


def wait_for_log(cid, expected, timeout):
    deadline = time.monotonic() + timeout
    logs = ""
    while time.monotonic() < deadline:
        logs = logs_of(cid)
        if expected in logs:
            return logs
        time.sleep(1)
    return logs


def wait_for_no_new_privs(cid, timeout):
    """PID 1 is the root entrypoint until it execs the service through setpriv."""
    deadline = time.monotonic() + timeout
    status = ""
    while time.monotonic() < deadline:
        status = subprocess.run([ENGINE, "exec", cid, "grep", "NoNewPrivs", "/proc/1/status"], capture_output=True, text=True).stdout
        if status.split() == ["NoNewPrivs:", "1"]:
            return status
        time.sleep(1)
    return status


def listening_ports(cid):
    tables = subprocess.run([ENGINE, "exec", cid, "cat", "/proc/net/tcp", "/proc/net/tcp6"], capture_output=True, text=True).stdout
    rows = [line.split() for line in tables.splitlines()]
    return {int(row[1].rsplit(":", 1)[1], 16) for row in rows if len(row) > 3 and row[3] == "0A"}


@pytest.mark.parametrize("image_name", ["debian13-postgres15", "debian13-postgres19"])
def test_postgres_boots_and_accepts_connections(boot, image_name):
    with boot(image_name) as cid:
        # the bootstrap server listens on 127.0.0.1 only and also logs "ready to accept connections"
        logs = wait_for_log(cid, 'listening on IPv4 address "0.0.0.0", port 5432', 120)
        assert 'listening on IPv4 address "0.0.0.0", port 5432' in logs, logs[-800:]
        status = wait_for_no_new_privs(cid, 30)
        assert status.split() == ["NoNewPrivs:", "1"], status


def test_tomcat_serves_http(boot):
    with boot("debian13-jdk25-tomcat11", "-p", f"{TOMCAT_PORT}:8084") as cid:
        deadline = time.monotonic() + 60
        last_error = None
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(f"http://localhost:{TOMCAT_PORT}/", timeout=2)
                return  # 200: something is deployed at root and answering
            except urllib.error.HTTPError as error:
                assert error.code == 404, f"unexpected http status: {error.code}"
                return  # connector up, no root webapp deployed: expected
            except Exception as error:  # connection refused while starting
                last_error = error
                time.sleep(1)
        pytest.fail(f"tomcat never answered: {last_error}\n{logs_of(cid)[-800:]}")


def test_caddy_binds_privileged_port_without_unprivileged_port_sysctl(boot):
    # docker lowers ip_unprivileged_port_start to 0 in every container, podman does not
    with boot("debian13-caddy2", "--sysctl", "net.ipv4.ip_unprivileged_port_start=1024") as cid:
        logs = wait_for_log(cid, "serving initial configuration", 30)
        assert "serving initial configuration" in logs, logs[-800:]
        assert 80 in listening_ports(cid), logs[-800:]
        status = wait_for_no_new_privs(cid, 10)
        assert status.split() == ["NoNewPrivs:", "1"], status


def test_sloth_keeps_running(boot):
    with boot("sloth") as cid:
        time.sleep(3)
        state = subprocess.run(
            [ENGINE, "inspect", "-f", "{{.State.Running}}", cid],
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert state == "true", f"sloth exited early:\n{logs_of(cid)[-800:]}"


def test_cinny_serves_the_client_and_falls_back_to_index(boot):
    with boot("debian13-nginx130-cinny5", "-p", f"{CINNY_PORT}:8080") as cid:
        deadline = time.monotonic() + 30
        last_error = None
        while time.monotonic() < deadline:
            try:
                for path in ("/", "/config.json", "/home/some/client/route"):
                    with urllib.request.urlopen(f"http://localhost:{CINNY_PORT}{path}", timeout=2) as response:
                        assert response.status == 200, path
                return
            except urllib.error.URLError as error:  # connection refused while starting
                last_error = error
                time.sleep(1)
        pytest.fail(f"cinny never answered: {last_error}\n{logs_of(cid)[-800:]}")


def test_grafana_loads_the_bundled_datasources(boot):
    with boot("debian13-monitoring-grafana", "-p", f"{GRAFANA_PORT}:3000") as cid:
        request = urllib.request.Request(f"http://localhost:{GRAFANA_PORT}/api/plugins?type=datasource")
        request.add_header("Authorization", "Basic " + base64.b64encode(b"admin:admin").decode())
        deadline = time.monotonic() + 60
        last_error = None
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(request, timeout=2) as response:
                    plugins = {plugin["id"] for plugin in json.load(response)}
                assert {"prometheus", "loki", "tempo"} <= plugins, sorted(plugins)
                return
            except (urllib.error.URLError, ConnectionError) as error:  # refused or reset while starting
                last_error = error
                time.sleep(1)
        pytest.fail(f"grafana never answered: {last_error}\n{logs_of(cid)[-800:]}")


def test_tempo_stores_a_trace_received_over_otlp(boot):
    trace_id = "5b8efff798038103d269b633813fc60c"
    now = time.time_ns()
    span = {"traceId": trace_id, "spanId": "eee19b7ec3c1b174", "name": "probe", "kind": 1,
            "startTimeUnixNano": str(now), "endTimeUnixNano": str(now + 1_000_000)}
    body = json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": [span]}]}]}).encode()
    with boot("debian13-monitoring-tempo", "-p", f"{TEMPO_PORT}:3200", "-p", f"{TEMPO_OTLP_PORT}:4318") as cid:
        deadline = time.monotonic() + 60
        last_error = None
        while time.monotonic() < deadline:
            try:
                send = urllib.request.Request(f"http://localhost:{TEMPO_OTLP_PORT}/v1/traces", data=body, headers={"Content-Type": "application/json"})
                urllib.request.urlopen(send, timeout=2).close()
                with urllib.request.urlopen(f"http://localhost:{TEMPO_PORT}/api/traces/{trace_id}", timeout=2) as response:
                    assert b"probe" in response.read()
                return
            except (urllib.error.URLError, ConnectionError) as error:  # not up yet, or trace not queryable yet (404)
                last_error = error
                time.sleep(1)
        pytest.fail(f"tempo never returned the trace: {last_error}\n{logs_of(cid)[-800:]}")


def test_deadspool_receives_mail_and_lists_it(boot):
    with boot("debian13-deadspool1", "-p", f"{DEADSPOOL_SMTP_PORT}:1025", "-p", f"{DEADSPOOL_HTTP_PORT}:8025") as cid:
        logs = wait_for_log(cid, "HTTP listening", 30)
        assert "HTTP listening" in logs, logs[-800:]
        status = wait_for_no_new_privs(cid, 10)
        assert status.split() == ["NoNewPrivs:", "1"], status
        with smtplib.SMTP("localhost", DEADSPOOL_SMTP_PORT, timeout=10) as smtp:
            smtp.sendmail("a@example.com", ["b@example.com"], "Subject: probe\r\n\r\nhello\r\n")
        with urllib.request.urlopen(f"http://localhost:{DEADSPOOL_HTTP_PORT}/api/messages", timeout=5) as response:
            page = json.load(response)
        assert [m["subject"] for m in page["messages"]] == ["probe"], page
        stored = subprocess.run([ENGINE, "exec", cid, "ls", "/opt/deadspool/data"], capture_output=True, text=True).stdout
        assert stored.count(".eml") == 1, stored


def test_step_ca_inits_and_serves(image):
    volume = subprocess.run([ENGINE, "volume", "create"], capture_output=True, text=True, check=True).stdout.strip()
    try:
        init = subprocess.run(
            [ENGINE, "run", "--rm", "-v", f"{volume}:/opt/step-ca/data", "--entrypoint", "bash", image("debian13-step-ca0"), "-c",
             "mkdir -p /opt/step-ca/data/secrets && echo test > /opt/step-ca/data/secrets/password"
             " && chown -R step-ca:docker-machines /opt/step-ca/data"
             " && step ca init --ssh --deployment-type=standalone --name=test --dns=localhost --address=:9000"
             " --provisioner=admin --password-file=/opt/step-ca/data/secrets/password"
             " --provisioner-password-file=/opt/step-ca/data/secrets/password"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert init.returncode == 0, init.stdout + init.stderr
        cid = subprocess.run(
            [ENGINE, "run", "-d", "-v", f"{volume}:/opt/step-ca/data", image("debian13-step-ca0")],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        try:
            logs = wait_for_log(cid, "Serving HTTPS on :9000", 30)
            assert "Serving HTTPS on :9000" in logs, logs[-800:]
            status = wait_for_no_new_privs(cid, 10)
            assert status.split() == ["NoNewPrivs:", "1"], status
            health = subprocess.run([ENGINE, "exec", cid, "step", "ca", "health", "--ca-url", "https://localhost:9000",
                                     "--root", "/opt/step-ca/data/certs/root_ca.crt"], capture_output=True, text=True)
            assert health.stdout.strip() == "ok", health.stdout + health.stderr
        finally:
            subprocess.run([ENGINE, "rm", "-f", cid], capture_output=True)
    finally:
        subprocess.run([ENGINE, "volume", "rm", volume], capture_output=True)
