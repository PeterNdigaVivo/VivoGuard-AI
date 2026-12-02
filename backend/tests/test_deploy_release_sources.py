import os
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
BASH = (
    Path(shutil.which("git")).resolve().parents[1] / "bin" / "bash.exe"
    if os.name == "nt" and shutil.which("git")
    else shutil.which("bash")
)
DOCKER_STUB = r"""
docker() {
  case "$1:$2" in
    compose:ps)
      if [ "$6" = "recorder" ]; then
        [ "$VERIFY_SCENARIO" != "missing" ] || return 0
        printf '%s\n' recorder-1 recorder-2
      elif [ "$6" = "streamer" ]; then
        printf '%s\n' streamer-1 streamer-2
      else
        printf '%s\n' "$6-1"
      fi
      ;;
    exec:*)
      if [ "$2" = recorder-2 ] && [ "$VERIFY_SCENARIO" = "mismatch" ]; then
        printf '%s\n' stale-image
      elif [ "$2" = recorder-2 ] && [ "$VERIFY_SCENARIO" = "unreadable" ]; then
        return 1
      elif [ "$2" = streamer-2 ] && [ "$7" = "$STALE_STREAMER_SOURCE" ]; then
        printf '%s\n' stale-streamer
      elif [[ "$7" == /app/streamer/* ]]; then
        git show "HEAD:streamer/streamer/${7#/app/streamer/}" | sha256sum
      else
        git show "HEAD:backend/${7#/app/}" | sha256sum
      fi
      ;;
    *) return 1 ;;
  esac
}
export -f docker
bash scripts/verify-release-sources.sh
"""


@pytest.mark.parametrize(
    ("scenario", "message"),
    [
        ("match", "Verified API, inference, recorder and streamer source checks"),
        ("missing", "no running container for recorder"),
        ("mismatch", "recorder source mismatch"),
        ("unreadable", "recorder source mismatch"),
    ],
)
def test_verify_running_release_sources(scenario, message):
    if BASH is None or not Path(BASH).is_file():
        pytest.skip("Bash is required by the Compose deployment scripts")

    result = subprocess.run(
        [str(BASH), "-c", DOCKER_STUB],
        cwd=ROOT,
        env={**os.environ, "VERIFY_SCENARIO": scenario, "STALE_STREAMER_SOURCE": ""},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert (result.returncode == 0) == (scenario == "match"), result.stderr
    assert message in result.stdout + result.stderr


@pytest.mark.parametrize("source", [
    "/app/streamer/main.py",
    "/app/app/stream/ffmpeg_worker.py",
    "/app/app/stream/http_snapshot_worker.py",
])
def test_verify_running_release_rejects_stale_source_on_second_streamer(source):
    if BASH is None or not Path(BASH).is_file():
        pytest.skip("Bash is required by the Compose deployment scripts")

    result = subprocess.run(
        [str(BASH), "-c", DOCKER_STUB],
        cwd=ROOT,
        env={**os.environ, "VERIFY_SCENARIO": "match", "STALE_STREAMER_SOURCE": source},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert f"streamer source mismatch ({source})" in result.stderr


REVISION_STUB = DOCKER_STUB.replace(
    "    exec:*)",
    r"""    container:inspect)
      case "$5" in
        frontend-1)
          if [ "$VERIFY_SCENARIO" = "stale_frontend" ]; then
            printf 'sha256:%064d\n' 1
          else
            printf 'sha256:%064d\n' 2
          fi ;;
        recorder-2)
          if [ "$VERIFY_SCENARIO" = "unlabeled_replica" ]; then
            printf 'sha256:%064d\n' 3
          else
            printf 'sha256:%064d\n' 2
          fi ;;
        worker-training-1)
          if [ "$VERIFY_SCENARIO" = "missing_worker_image" ]; then
            printf 'sha256:%064d\n' 4
          else
            printf 'sha256:%064d\n' 2
          fi ;;
        *) printf 'sha256:%064d\n' 2 ;;
      esac ;;
    image:inspect)
      case "$5" in
        "$(printf 'sha256:%064d' 1)") printf '%040d\n' 1 ;;
        "$(printf 'sha256:%064d' 2)") git rev-parse HEAD ;;
        "$(printf 'sha256:%064d' 3)") printf '\n' ;;
        *) return 1 ;;
      esac ;;
    exec:*)""",
).replace(
    "bash scripts/verify-release-sources.sh",
    'bash scripts/verify-release-sources.sh "$(git rev-parse HEAD)" frontend worker-training recorder',
)


@pytest.mark.parametrize(("scenario", "success", "message"), [
    ("match", True, "Verified running application image revisions"),
    ("stale_frontend", False, "frontend image revision does not match"),
    ("unlabeled_replica", False, "recorder image revision does not match"),
    ("missing_worker_image", False, "cannot read the running image revision for worker-training"),
])
def test_deploy_verifies_actual_image_revisions(scenario, success, message):
    if BASH is None or not Path(BASH).is_file():
        pytest.skip("Bash is required by the Compose deployment scripts")

    result = subprocess.run(
        [str(BASH), "-c", REVISION_STUB],
        cwd=ROOT,
        env={**os.environ, "VERIFY_SCENARIO": scenario, "STALE_STREAMER_SOURCE": ""},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert (result.returncode == 0) is success
    assert message in result.stdout + result.stderr


def test_deploy_verifies_running_sources_after_container_replacement():
    script = (ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")

    assert (
        script.index("docker compose restart nginx")
        < script.index('bash scripts/verify-release-sources.sh "$release_revision" "${app_services[@]}"')
        < script.index("Deploy complete.")
    )


ROLLBACK_STUB = r"""
first=$(printf 'a%.0s' {1..64})
second=$(printf 'b%.0s' {1..64})
docker() {
  case "$1:$2" in
    compose:ps)
      case "$6" in
        recorder) printf '%s\n' recorder-1 recorder-2 ;;
        frontend)
          [ "$ROLLBACK_SCENARIO" != "list_failure" ] || return 1
          [ "$ROLLBACK_SCENARIO" != "multiple_missing" ] || printf '%s\n' frontend-1
          return 0
          ;;
        *) return 1 ;;
      esac
      ;;
    container:inspect)
      case "$5" in
        recorder-1) printf 'sha256:%s\n' "$first" ;;
        recorder-2|frontend-1) printf 'sha256:%s\n' "$second" ;;
        *) return 1 ;;
      esac
      ;;
    image:inspect)
      case "$5" in
        sha256:"$first"|vivoguard/rollback:recorder-"$first")
          printf 'sha256:%s\n' "$first"
          ;;
        sha256:"$second")
          case "$ROLLBACK_SCENARIO" in missing_image|multiple_missing) return 1 ;; esac
          printf 'sha256:%s\n' "$second"
          ;;
        vivoguard/rollback:recorder-"$second")
          if [ "$ROLLBACK_SCENARIO" = "tag_mismatch" ]; then
            printf 'sha256:%s\n' "$first"
          else
            printf 'sha256:%s\n' "$second"
          fi
          ;;
        *) return 1 ;;
      esac
      ;;
    image:tag)
      printf 'tag %s %s\n' "$3" "$4"
      ;;
    *) return 1 ;;
  esac
}
export first second
export -f docker
bash scripts/pin-rollback-images.sh ${ROLLBACK_CHECK:+--check} recorder frontend
"""


@pytest.mark.parametrize(
    ("scenario", "check_only", "success", "expected_tags", "failed_services"),
    [
        ("match", False, True, 2, ()),
        ("missing_image", False, False, 0, ("recorder",)),
        ("multiple_missing", False, False, 0, ("recorder", "frontend")),
        ("list_failure", False, False, 0, ("frontend",)),
        ("tag_mismatch", False, False, 2, ()),
        ("match", True, True, 0, ()),
        ("multiple_missing", True, False, 0, ("recorder", "frontend")),
    ],
)
def test_rollback_inventory_completes_before_pinning(
    scenario, check_only, success, expected_tags, failed_services,
):
    if BASH is None or not Path(BASH).is_file():
        pytest.skip("Bash is required by the Compose deployment scripts")

    result = subprocess.run(
        [str(BASH), "-c", ROLLBACK_STUB],
        cwd=ROOT,
        env={
            **os.environ,
            "ROLLBACK_SCENARIO": scenario,
            "ROLLBACK_CHECK": "1" if check_only else "",
        },
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert (result.returncode == 0) is success
    first, second = "a" * 64, "b" * 64
    tags = [line for line in result.stdout.splitlines() if line.startswith("tag ")]
    assert len(tags) == expected_tags
    if expected_tags:
        assert tags == [
            f"tag sha256:{first} vivoguard/rollback:recorder-{first}",
            f"tag sha256:{second} vivoguard/rollback:recorder-{second}",
        ]
    if not success:
        assert "Rollback preflight failed" in result.stderr
    for service in failed_services:
        assert service in result.stderr
    if check_only and success:
        assert "Rollback image availability check passed" in result.stdout


def test_deploy_pins_rollback_images_before_building_or_migrating():
    script = (ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")

    assert (
        script.index('bash scripts/pin-rollback-images.sh "${app_services[@]}"')
        < script.index("docker compose build api")
        < script.index("alembic upgrade head")
    )
    assert (
        script.index("application build inputs differ from Git HEAD")
        < script.index('export VIVOGUARD_RELEASE_REVISION="$release_revision"')
        < script.index("docker compose build api")
    )
