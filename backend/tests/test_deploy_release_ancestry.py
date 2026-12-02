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
STUB = r"""
git() {
  case "$1" in
    rev-parse)
      if [ "$2" = --is-shallow-repository ]; then
        if [ "$SCENARIO" = shallow ]; then printf 'true\n'; else printf 'false\n'; fi
      else
        printf 'cccccccccccccccccccccccccccccccccccccccc\n'
      fi
      ;;
    status)
      if [ "$SCENARIO" = dirty_build ]; then
        printf '?? frontend/changed-source.ts\n'
      fi
      ;;
    cat-file)
      [ "$2" = -e ] || return 2
      [ "$SCENARIO:$3" != "local_missing:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb^{commit}" ]
      ;;
    merge-base)
      [ "$2" = --is-ancestor ] || return 2
      if [ "$SCENARIO:$3" = "ancestry_error:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" ]; then
        return 128
      fi
      printf 'checked %s\n' "$3"
      [ "$3" = aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa ]
      ;;
    *) return 2 ;;
  esac
}
docker() {
  case "$1:$2" in
    compose:ps)
      [[ "$SCENARIO" != first_install ]] || return 0
      case "$6" in
        api) printf 'api-1\napi-2\n' ;;
        worker-alerts) [[ "$SCENARIO" != list_error && "$SCENARIO" != multiple_failures ]] || return 1 ;;
        streamer) printf 'streamer-1\n' ;;
        worker-training)
          if [ "$SCENARIO" = unlabeled_training ]; then printf 'training-1\n'; fi
          ;;
        worker-inference|recorder|frontend) return 0 ;;
        *) return 2 ;;
      esac
      ;;
    container:inspect)
      case "$5:$SCENARIO" in
        api-1:*) printf 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n' ;;
        api-2:included|api-2:list_error|api-2:streamer_missing|api-2:unlabeled_training)
          printf 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n' ;;
        streamer-1:streamer_missing) printf 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\n' ;;
        streamer-1:*) printf 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n' ;;
        api-2:legacy|training-1:unlabeled_training) printf '\n' ;;
        api-2:missing_release|api-2:local_missing|api-2:ancestry_error|api-2:multiple_failures|api-2:shallow)
          printf 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\n' ;;
        api-2:bad_label) printf 'invalid-label\n' ;;
        api-2:inspect_error) return 1 ;;
        *) return 2 ;;
      esac
      ;;
    *) return 2 ;;
  esac
}
export -f docker git
"""


@pytest.mark.parametrize(
    ("scenario", "success", "diagnostic"),
    [
        ("included", True, ""),
        ("first_install", True, ""),
        ("legacy", False, "missing running revision label for api"),
        ("unlabeled_training", False, "missing running revision label for worker-training"),
        ("missing_release", False, "api revision " + "b" * 40 + " is absent"),
        ("local_missing", False, "api revision " + "b" * 40 + " is missing from the local Git repository"),
        ("ancestry_error", False, "cannot verify ancestry for api revision"),
        ("shallow", False, "is unproven in this shallow repository"),
        ("multiple_failures", False, "cannot list running containers for worker-alerts"),
        ("bad_label", False, "invalid running revision label for api"),
        ("inspect_error", False, "cannot inspect the running revision for api"),
        ("list_error", False, "cannot list running containers for worker-alerts"),
    ],
)
def test_release_preflight_checks_live_revisions(scenario, success, diagnostic):
    if BASH is None or not Path(BASH).is_file():
        pytest.skip("Bash is required by the Compose deployment scripts")

    result = subprocess.run(
        [str(BASH), "-c",
         STUB + "bash scripts/verify-release-ancestry.sh HEAD api worker-alerts worker-training"],
        cwd=ROOT,
        env={**os.environ, "SCENARIO": scenario},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert (result.returncode == 0) is success, result.stderr
    assert ("checked " + "a" * 40 in result.stdout) is (scenario != "first_install")
    if diagnostic:
        assert diagnostic in result.stderr
    if scenario == "multiple_failures":
        assert "api revision " + "b" * 40 + " is absent" in result.stderr
    if scenario == "local_missing":
        assert "checked " + "b" * 40 not in result.stdout


@pytest.mark.parametrize(("scenario", "reason"), [
    ("streamer_missing", "streamer revision " + "b" * 40 + " is absent"),
    ("unlabeled_training", "missing running revision label for worker-training"),
    ("dirty_build", "application build inputs differ from Git HEAD"),
])
def test_deploy_preflight_refuses_unverified_build_inputs(scenario, reason):
    if BASH is None or not Path(BASH).is_file():
        pytest.skip("Bash is required by the Compose deployment scripts")

    script = (ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")
    start = script.index("release_revision=$(git rev-parse")
    end = script.index("bash scripts/pin-rollback-images.sh")
    preflight = script[start:end]
    result = subprocess.run(
        [str(BASH), "-c", "set -euo pipefail\n" + STUB + preflight],
        cwd=ROOT,
        env={**os.environ, "SCENARIO": scenario},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert result.returncode == 1
    assert reason in result.stderr
    if scenario == "dirty_build":
        assert "frontend/changed-source.ts" not in result.stderr
        assert "checked" not in result.stdout


def test_deploy_checks_release_ancestry_before_building_or_migrating():
    script = (ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8")

    assert (
        script.index('bash scripts/verify-release-ancestry.sh "$release_revision" "${app_services[@]}"')
        < script.index('bash scripts/pin-rollback-images.sh')
        < script.index("docker compose build api")
        < script.index("alembic upgrade head")
    )
