from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

import pytest


ROOT = Path(__file__).resolve().parents[2]


def _included(path, rules):
    # Model the literal, subtree, and recursive basename rules used here.
    path = PurePosixPath(path)
    included = True
    for rule in rules:
        pattern = rule.removeprefix("!")
        if pattern.startswith("**/"):
            candidates = (part.name for part in (path, *path.parents))
            pattern = pattern.removeprefix("**/")
        else:
            candidates = (str(part) for part in (path, *path.parents))
        if any(fnmatchcase(candidate, pattern) for candidate in candidates):
            included = rule.startswith("!")
    return included


@pytest.mark.parametrize(("context", "required", "private_or_generated"), [
    (
        ".",
        ("streamer/Dockerfile", "streamer/streamer/main.py", "backend/app/main.py"),
        (".env", ".git/config", "data/recordings/clip.mp4", "deploy/ssl/server.key",
         "backend/tests/test_docker_build_contexts.py", "backend/.env",
         "backend/app/private/.env.production", "streamer/streamer/__pycache__/main.pyc"),
    ),
    (
        "backend",
        ("Dockerfile.api", "Dockerfile.worker", "requirements.api.txt",
         "requirements.worker.base.txt", "requirements.worker.cuda.txt", "alembic.ini",
         "alembic/env.py", "app/main.py", "scripts/diagnostic.py"),
        (".env", "tests/test_docker_build_contexts.py", "data/clip.mp4",
         "app/private/.env", "alembic/__pycache__/env.pyc", "scripts/cert.pem"),
    ),
    (
        "frontend",
        ("Dockerfile", "package.json", "package-lock.json", "index.html", "nginx.conf",
         "vite.config.ts", "tsconfig.json", "postcss.config.js", "tailwind.config.js",
         "src/main.tsx", "public/favicon.svg"),
        (".env.production", "node_modules/vite/package.json", "dist/index.html",
         "src/config.local", "src/nested/.env", "public/server.key"),
    ),
])
def test_build_context_keeps_inputs_and_excludes_secrets_and_generated_files(
    context, required, private_or_generated,
):
    rules = [
        line for line in (ROOT / context / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    ]

    assert rules[0] == "**"
    assert all(_included(path, rules) for path in required)
    assert not any(_included(path, rules) for path in private_or_generated)
