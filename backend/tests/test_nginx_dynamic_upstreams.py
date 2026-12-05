from pathlib import Path


def test_nginx_resolves_compose_upstreams_dynamically():
    root = Path(__file__).resolve().parents[2]
    config = (root / "deploy" / "nginx" / "nginx.conf").read_text()

    assert "resolver 127.0.0.11" in config
    assert "proxy_pass $api_upstream;" in config
    assert "proxy_pass $frontend_upstream;" in config
    assert "proxy_pass http://api:8000/;" not in config
    assert "proxy_pass http://frontend:80/;" not in config


def test_deploy_gate_checks_public_proxy_path():
    root = Path(__file__).resolve().parents[2]
    deploy = (root / "scripts" / "deploy.sh").read_text()

    assert "http://127.0.0.1/api/healthz" in deploy
    assert "wget --no-check-certificate" in deploy
    assert "nginx cannot reach the healthy API" in deploy


def test_deploy_gate_waits_for_inference_coverage_recovery():
    root = Path(__file__).resolve().parents[2]
    deploy = (root / "scripts" / "deploy.sh").read_text()

    assert "vg:inference:health" in deploy
    assert "docker compose exec -T api python -m app.utils.inference_recovery" in deploy
    assert "inference or recording coverage failed to recover after deploy" in deploy


def test_deploy_gate_uses_a_cutoff_after_application_recreation():
    root = Path(__file__).resolve().parents[2]
    deploy = (root / "scripts" / "deploy.sh").read_text()
    start = deploy.index("docker compose up -d\n")
    cutoff = deploy.index("INFERENCE_RECOVERY_AFTER=$(date +%s)")
    gate = deploy.index('app.utils.inference_recovery --after "$INFERENCE_RECOVERY_AFTER"')

    recorder_gate = deploy.index('--recording-after "$INFERENCE_RECOVERY_AFTER"')
    success = deploy.index("Deploy complete.")

    assert start < cutoff < gate < recorder_gate < success
    assert "&& docker compose exec -T recorder" in deploy[gate:recorder_gate]
    assert '--minimum-cameras "$DEPLOY_MIN_FRESH_CAMERAS"' in deploy[gate:recorder_gate]
    assert '--minimum-cameras "$DEPLOY_MIN_RECORDING_CAMERAS"' in deploy[recorder_gate:success]
    assert deploy.index("Deployment camera minimums must be nonnegative integers") < start


def test_deploy_captures_pre_release_coverage_before_changing_services():
    root = Path(__file__).resolve().parents[2]
    deploy = (root / "scripts" / "deploy.sh").read_text()

    running = deploy.index("docker compose ps --status running -q worker-inference")
    baseline = deploy.index("--baseline-fresh-minimum")
    set_minimum = deploy.index('DEPLOY_MIN_FRESH_CAMERAS="$live_fresh_minimum"')
    assert deploy.index('docker compose build "${app_services[@]:1}"') < running
    assert running < baseline < set_minimum < deploy.index("docker compose up -d postgres redis")
    assert 'if [ -n "$running_inference" ]' in deploy[running:baseline]
    assert 'exit 1' in deploy[baseline:set_minimum]


def test_deploy_captures_recording_coverage_before_changing_services():
    root = Path(__file__).resolve().parents[2]
    deploy = (root / "scripts" / "deploy.sh").read_text()

    running = deploy.index("docker compose ps --status running -q recorder")
    baseline = deploy.index("--baseline-recording-minimum")
    set_minimum = deploy.index('DEPLOY_MIN_RECORDING_CAMERAS="$live_recording_minimum"')
    assert running < baseline < set_minimum < deploy.index("docker compose up -d postgres redis")
    assert "GET vg:recording:health" in deploy[running:baseline]
    assert 'if [ -n "$running_recorder" ]' in deploy[running:baseline]
    assert 'exit 1' in deploy[baseline:set_minimum]


def test_deploy_inference_timeout_uses_aggregate_diagnostics():
    root = Path(__file__).resolve().parents[2]
    deploy = (root / "scripts" / "deploy.sh").read_text()
    timeout = deploy.split('echo "inference or recording coverage failed to recover after deploy"', 1)[1]
    timeout = timeout.split("exit 1", 1)[0]

    assert "python -m app.utils.inference_recovery --summary" in timeout
    assert '--recording-after "$INFERENCE_RECOVERY_AFTER" --explain' in timeout
    assert "docker compose logs" not in timeout
    assert "latest inference health: %s" not in timeout
