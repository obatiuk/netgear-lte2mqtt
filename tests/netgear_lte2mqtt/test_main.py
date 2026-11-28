import logging
import os
import re
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from netgear_lte2mqtt.main import main

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE_PATH = PROJECT_ROOT / "deploy" / "Dockerfile"
MAKEFILE_PATH = PROJECT_ROOT / "Makefile"
WORKFLOW_PATH = PROJECT_ROOT / ".github" / "workflows" / "release.yml"
SRC_DIR = PROJECT_ROOT / "src" / "netgear_lte2mqtt"
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")
MAKEFILE_PROFILE_RE = re.compile(r"^#\s*makefile-profile:", re.MULTILINE)
FORBIDDEN_APP_LIST_RE = re.compile(
    r"^(?:SETUP|INSTALL|FILES|PATCH|BACKUP|UPDATE|ENV|CHECK_DEV)\s*[:+?]?=",
    re.MULTILINE,
)
EXPECTED_MAKEFILE_BANNERS = (
    "Configuration",
    "Setup & Toolchain",
    "Packages & Services",
    "Lifecycle",
    "Updates",
    "Cleaning",
    "Verification",
    "Aliases",
    "Main Targets",
)
EXPECTED_HELP_TARGETS = (
    ("Build", ("build", "docker-build", "publish")),
    ("Lifecycle", ("run", "docker-start", "docker-stop")),
    ("Maintenance", ("update", "clean")),
    ("Verification", ("format", "lint", "audit", "fix-audit", "test")),
    ("Bootstrap & General", ("setup", "env", "all", "check", "print", "print-vars", "help")),
)
DURATION_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)(ns|us|\u00b5s|ms|s|m|h)")
DURATION_UNIT_SECONDS = {
    "ns": 1e-9,
    "us": 1e-6,
    "\u00b5s": 1e-6,
    "ms": 1e-3,
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
}


def _clean_make_env() -> dict[str, str]:
    """Returns a copy of os.environ with GNU Make recursion flags cleared."""
    return {
        **os.environ,
        "MAKEFLAGS": "",
        "MFLAGS": "",
        "GNUMAKEFLAGS": "",
        "MAKELEVEL": "",
    }


def _parse_go_duration_seconds(raw: str) -> float:
    """Parses a Dockerfile/Go duration literal into seconds, raising ValueError if invalid."""
    if not raw or raw.startswith("-"):
        raise ValueError(f"Invalid positive duration: {raw!r}")
    unsigned = raw.removeprefix("+")
    pos = 0
    total = 0.0
    for match in DURATION_TOKEN_RE.finditer(unsigned):
        if match.start() != pos:
            raise ValueError(f"Invalid duration syntax: {raw!r}")
        total += float(match.group(1)) * DURATION_UNIT_SECONDS[match.group(2)]
        pos = match.end()
    if pos != len(unsigned) or pos == 0:
        raise ValueError(f"Invalid duration syntax: {raw!r}")
    return total


class TestMain:
    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.main.get_config")
    @patch("netgear_lte2mqtt.main.MonitorApp")
    async def test_main_success(self, mock_app_cls: MagicMock, mock_get_config: MagicMock) -> None:
        # Verify main bootstraps config, sets log level, and runs MonitorApp
        # Setup mocks
        mock_config = MagicMock()
        mock_config.LOG_LEVEL = "DEBUG"
        mock_get_config.return_value = mock_config

        mock_app = mock_app_cls.return_value
        mock_app.run = AsyncMock()

        # main is an async function, so we must await it in tests
        await main()

        mock_get_config.assert_called_once()
        assert logging.getLogger().level == logging.DEBUG
        mock_app_cls.assert_called_once_with(mock_config)
        mock_app.run.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("netgear_lte2mqtt.main.get_config")
    async def test_main_config_error(self, mock_get_config: MagicMock) -> None:
        # Verify startup exceptions are logged and exit with code 1
        # Simulate config failure during bootstrap
        mock_get_config.side_effect = Exception("Config Error")

        # main catches the exception inside its try-except and calls sys.exit(1)
        with patch("sys.exit") as mock_exit:
            await main()
            mock_exit.assert_called_once_with(1)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("is_healthy", "expected_exit_code"),
        [
            (True, 0),
            (False, 1),
        ],
    )
    async def test_main_healthcheck_flag(self, is_healthy: bool, expected_exit_code: int) -> None:
        # Verify --healthcheck exits with 0 when healthy and 1 when unhealthy
        with (
            patch("sys.argv", ["netgear_lte2mqtt.main", "--healthcheck"]),
            patch("netgear_lte2mqtt.main.check_health", return_value=is_healthy),
            pytest.raises(SystemExit) as exc_info,
        ):
            await main()

        assert exc_info.value.code == expected_exit_code

    def test_dockerfile_healthcheck_options_are_valid(self) -> None:
        # Regression: Verify Dockerfile HEALTHCHECK flags use strictly positive durations and target --healthcheck
        logical_lines: list[str] = []
        current = ""
        for raw_line in DOCKERFILE_PATH.read_text(encoding="utf-8").splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.endswith("\\"):
                current += f"{stripped[:-1].rstrip()} "
            else:
                logical_lines.append(f"{current}{stripped}")
                current = ""

        healthchecks = [line for line in logical_lines if line.startswith("HEALTHCHECK ")]
        assert len(healthchecks) == 1

        before_cmd, sep, cmd_part = healthchecks[0].removeprefix("HEALTHCHECK ").partition("CMD ")
        assert sep == "CMD "
        assert "netgear_lte2mqtt.main" in cmd_part
        assert "--healthcheck" in cmd_part

        for token in before_cmd.split():
            assert token.startswith("--"), f"Unexpected HEALTHCHECK token: {token!r}"
            assert "=" in token, f"Missing value in HEALTHCHECK option: {token!r}"
            flag, value = token.removeprefix("--").split("=", 1)
            match flag:
                case "interval" | "timeout" | "start-period" | "start-interval":
                    assert _parse_go_duration_seconds(value) > 0, f'Interval "{flag}" must be positive, got {value!r}'
                case "retries":
                    assert int(value) >= 1
                case _:
                    pytest.fail(f"Unknown HEALTHCHECK option: --{flag}")

    def test_ci_and_makefile_use_non_mutating_check_gate(self) -> None:
        # Verify Makefile check target is non-mutating umbrella gate and GitHub Actions CI invokes make check
        makefile_text = MAKEFILE_PATH.read_text(encoding="utf-8")
        assert "\ncheck: $(CHECK) ## " in makefile_text

        dry_run = subprocess.run(
            ["make", "--no-print-directory", "-nB", "check"],
            cwd=PROJECT_ROOT,
            env=_clean_make_env(),
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        joined_check = dry_run.stdout
        assert "ruff format --check" in joined_check
        assert "ruff check" in joined_check
        assert "--fix" not in joined_check
        assert "--cov" not in joined_check
        assert "pyright" in joined_check
        assert "audit" in joined_check
        assert "pytest" in joined_check

        workflow_text = WORKFLOW_PATH.read_text(encoding="utf-8")
        top_header, _, jobs_section = workflow_text.partition("\njobs:\n")
        assert "run: make check" in workflow_text
        assert "run: make build" not in workflow_text
        assert "concurrency:" in top_header
        assert "cancel-in-progress: ${{ github.event_name == 'pull_request' }}" in top_header
        assert "packages: write" not in top_header
        assert "packages: write" in jobs_section

    def test_makefile_section_order_and_help_grouping(self) -> None:
        # Verify Makefile section order, <=120-col .PHONY declarations, and grouped POSIX awk help output
        makefile_text = MAKEFILE_PATH.read_text(encoding="utf-8")
        lines = makefile_text.splitlines()
        border = "#" * 120

        assert MAKEFILE_PROFILE_RE.search(makefile_text) is None
        assert FORBIDDEN_APP_LIST_RE.search(makefile_text) is None
        assert "printvars" not in makefile_text
        assert "\ninstall:" not in makefile_text

        banners: list[str] = []
        idx = 0
        while idx < len(lines):
            if lines[idx].startswith("####"):
                assert lines[idx] == border, f"Line {idx + 1}: banner border must be 120 '#' chars"
                assert idx + 3 < len(lines), f"Line {idx + 1}: truncated 4-line banner"
                assert lines[idx + 1] == "#", f"Line {idx + 2}: expected bare '#' spacer"
                assert lines[idx + 2].startswith("# "), f"Line {idx + 3}: expected '# <Section>' title"
                assert lines[idx + 3] == "#", f"Line {idx + 4}: expected bare '#' spacer"
                banners.append(lines[idx + 2][2:])
                idx += 4
                continue
            if lines[idx].startswith(".PHONY:"):
                assert len(lines[idx]) <= 120
                assert not lines[idx].endswith("\\")
                for file_var in ("VENV_DIR", "FLAG_FILE", "REQ_FILE", "FILES", "ENV"):
                    assert f"$({file_var})" not in lines[idx]
            idx += 1

        assert tuple(banners) == EXPECTED_MAKEFILE_BANNERS

        help_run = subprocess.run(
            ["make", "--no-print-directory", "help"],
            cwd=PROJECT_ROOT,
            env=_clean_make_env(),
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        plain_help = ANSI_ESCAPE_RE.sub("", help_run.stdout)
        assert plain_help.startswith("Usage:\n  make <target>\n\n")

        sections: list[tuple[str, tuple[str, ...]]] = []
        for block in plain_help.removeprefix("Usage:\n  make <target>\n\n").strip().split("\n\n"):
            block_lines = block.splitlines()
            heading = block_lines[0]
            targets = tuple(entry.split()[0] for entry in block_lines[1:])
            sections.append((heading, targets))

        assert tuple(sections) == EXPECTED_HELP_TARGETS

    def test_python_sources_are_plain_ascii(self) -> None:
        # Verify Python production modules contain only plain ASCII characters
        for py_file in sorted(SRC_DIR.glob("*.py")):
            content = py_file.read_text(encoding="utf-8")
            assert content.isascii(), f"Non-ASCII character found in {py_file.name}"
