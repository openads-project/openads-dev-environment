#!/usr/bin/env python3

# Copyright Institute for Automotive Engineering (ika), RWTH Aachen University
# SPDX-License-Identifier: Apache-2.0

"""Repository consistency checks.

Usage:
    python3 .openads-dev-environment/scripts/check_repository_consistency.py \
        [--repo-root PATH] [--only ID[,ID...]] [--skip ID[,ID...]]
"""

from __future__ import annotations

import argparse
import difflib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


@dataclass(frozen=True)
class CheckResult:
    check_id: str
    name: str
    passed: bool
    message: str
    details: list[str]


@dataclass(frozen=True)
class CheckContext:
    repo_root: Path
    selected_check_ids: tuple[str, ...] = ()


CheckFn = Callable[[CheckContext], CheckResult]


CPP_EXTENSIONS = (".hpp", ".h", ".hh", ".hxx", ".cpp", ".cc", ".cxx")
PYTHON_EXTENSION = ".py"
COPYRIGHT_HEADER_EXTENSIONS = (".hpp", ".cpp", ".py")

RE_CPP_NODE_PUBLIC = re.compile(r"public\s+rclcpp::Node")
RE_CPP_NODE_BASE_INIT = re.compile(r":\s*Node\s*\(")
RE_CPP_DECLARE_AND_LOAD = re.compile(r"\bdeclareAndLoadParameter\b")

RE_PY_NODE_CLASS = re.compile(r"class\s+\w+\s*\(([^)]*\bNode\b[^)]*)\)\s*:")
RE_PY_RCLPY_HINT = re.compile(r"\brclpy\b")
RE_PY_DECLARE_AND_LOAD = re.compile(r"def\s+declare_and_load_parameter\s*\(")
RE_CPP_STRING_LITERAL = re.compile(r'^(?:u8|u|U|L)?"(?:\\.|[^"\\])*"$')
RE_PY_STRING_LITERAL = re.compile(r"^[rRuUbB]?(?:'[^'\\]*(?:\\.[^'\\]*)*'|\"[^\"\\]*(?:\\.[^\"\\]*)*\")$")
RE_CMAKE_TARGET_DECL = re.compile(r"^\s*add_(?:executable|library)\s*\(", re.MULTILINE)
RE_COPYRIGHT_HEADER = re.compile(r"\bcopyright\b", re.IGNORECASE)
RE_LICENSE_WORD = re.compile(r"\blicen[cs]e(?:d)?\b", re.IGNORECASE)
RE_SPDX_LICENSE_IDENTIFIER = re.compile(r"SPDX-License-Identifier:\s*(.+)", re.IGNORECASE)
RE_TODO_PLACEHOLDER = re.compile(r"\b(?:TODO|TBD)\b", re.IGNORECASE)
RE_KEYWORD_DEFAULT_VALUE = re.compile(
    r"default_value\s*=\s*([rRuUbB]?(?:'[^'\\]*(?:\\.[^'\\]*)*'|\"[^\"\\]*(?:\\.[^\"\\]*)*\"))"
)
RE_LAUNCH_EXECUTABLE = re.compile(r"""executable\s*=\s*["']([^"']+)["']""")
SPECIAL_TOPICS = {"/clock", "/tf", "/tf_static", "/diagnostics"}

ANSI_RESET = "\033[0m"
ANSI_GREEN = "\033[32m"
ANSI_RED = "\033[31m"
ANSI_YELLOW = "\033[33m"

EXPECTED_CMAKE_LINT_LINES = """find_package(ament_lint_auto REQUIRED)
  set(ament_cmake_clang_format_CONFIG_FILE ${CMAKE_CURRENT_SOURCE_DIR}/../.vscode/format/.clang-format)
  set(ament_cmake_clang_tidy_CONFIG_FILE ${CMAKE_CURRENT_SOURCE_DIR}/../.vscode/lint/.clang-tidy)
  set(ament_cmake_flake8_CONFIG_FILE ${CMAKE_CURRENT_SOURCE_DIR}/../.vscode/lint/ament_flake8.ini)
  ament_lint_auto_find_test_dependencies()"""

EXPECTED_PACKAGEXML_TESTDEPENDS = """  <test_depend>ament_lint_auto</test_depend>
  <test_depend>ament_cmake_clang_format</test_depend>
  <test_depend>ament_cmake_clang_tidy</test_depend>
  <test_depend>ament_cmake_flake8</test_depend>"""


def run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def run_command(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=cwd,
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def git_status_porcelain(repo_root: Path) -> list[str]:
    status = run_git(["status", "--porcelain=v1", "--untracked-files=all"], cwd=repo_root)
    if status.returncode != 0:
        raise RuntimeError(status.stderr.strip() or "git status failed")
    lines = [line for line in status.stdout.splitlines() if line.strip()]
    return sorted(lines)


def git_tracked_files(repo_root: Path) -> list[Path]:
    tracked = run_git(["ls-files"], cwd=repo_root)
    if tracked.returncode != 0:
        raise RuntimeError(tracked.stderr.strip() or "git ls-files failed")

    files: list[Path] = []
    for line in tracked.stdout.splitlines():
        if not line.strip():
            continue
        files.append(repo_root / line.strip())
    return files


def normalize_whitespace(text: str) -> str:
    return " ".join(text.split())


def has_todo_placeholder(text: str) -> bool:
    return bool(RE_TODO_PLACEHOLDER.search(text))


def extract_header_license_notice(header_text: str) -> str:
    spdx_match = RE_SPDX_LICENSE_IDENTIFIER.search(header_text)
    if spdx_match is not None:
        return normalize_whitespace(spdx_match.group(1))

    for line in header_text.splitlines():
        normalized_line = normalize_whitespace(line.lstrip("#/ *\t"))
        if normalized_line and RE_LICENSE_WORD.search(normalized_line):
            return normalized_line

    return ""


def find_missing_template_line(actual_text: str, template_text: str) -> tuple[int, str] | None:
    actual_lines = actual_text.replace("\r\n", "\n").split("\n")
    template_lines = template_text.replace("\r\n", "\n").split("\n")

    actual_index = 0
    for template_line_no, template_line in enumerate(template_lines, start=1):
        while actual_index < len(actual_lines):
            if actual_lines[actual_index] == template_line:
                actual_index += 1
                break
            actual_index += 1
        else:
            return template_line_no, template_line

    return None


def collect_element_text(element: ET.Element | None) -> str:
    if element is None:
        return ""
    return normalize_whitespace(" ".join(part for part in element.itertext()))


def quote_doxygen_value(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def build_doxygen_input_value(paths: list[Path]) -> str:
    return " \\\n".join(quote_doxygen_value(str(path)) for path in paths)


def resolve_path_from_doxygen(repo_root: Path, raw_path: str | None) -> Path | None:
    if not raw_path:
        return None

    path = Path(raw_path)
    if not path.is_absolute():
        path = repo_root / path

    try:
        return path.resolve()
    except OSError:
        return path


def path_to_repo_relative_string(repo_root: Path, path: Path | None) -> str | None:
    if path is None:
        return None

    try:
        return path.relative_to(repo_root).as_posix()
    except ValueError:
        return str(path)


def path_with_line(path: str, line: str | None) -> str:
    if not line or not line.isdigit() or int(line) <= 0:
        return path
    return f"{path}:{line}"


@dataclass(frozen=True)
class ConsistencyRunResult:
    returncode: int
    results: dict[str, tuple[bool, str]]
    output: str


def parse_consistency_output(output: str) -> dict[str, tuple[bool, str]]:
    results: dict[str, tuple[bool, str]] = {}
    for line in output.splitlines():
        match = re.match(r"^(PASS|FAIL)\s+(\S+)\s+(.*)$", line)
        if match is None:
            continue
        status, check_id, message = match.groups()
        results[check_id] = (status == "PASS", message.strip())
    return results


def ensure_git_revision_available(repo_dir: Path, revision: str) -> str | None:
    exists = run_git(["cat-file", "-e", f"{revision}^{{commit}}"], cwd=repo_dir)
    remote_main = run_git(["rev-parse", "refs/remotes/origin/main"], cwd=repo_dir)
    if exists.returncode == 0 and remote_main.stdout.strip() == revision:
        return None

    fetch = run_git(
        ["fetch", "--depth=1", "origin", "refs/heads/main:refs/remotes/origin/main"],
        cwd=repo_dir,
    )
    if fetch.returncode != 0:
        return fetch.stderr.strip() or "git fetch failed"

    exists = run_git(["cat-file", "-e", f"{revision}^{{commit}}"], cwd=repo_dir)
    if exists.returncode != 0:
        return exists.stderr.strip() or f"revision is unavailable after fetch: {revision}"

    return None


def clone_repo_at_head(source_repo: Path, destination: Path) -> str | None:
    clone = run_command(["git", "clone", "--no-checkout", str(source_repo), str(destination)], cwd=source_repo)
    if clone.returncode != 0:
        return clone.stderr.strip() or "git clone failed"

    source_origin = run_git(["remote", "get-url", "origin"], cwd=source_repo)
    if source_origin.returncode == 0 and source_origin.stdout.strip():
        set_origin = run_git(
            ["remote", "set-url", "origin", source_origin.stdout.strip()],
            cwd=destination,
        )
        if set_origin.returncode != 0:
            return set_origin.stderr.strip() or "git remote set-url origin failed"

    checkout = run_git(["checkout", "--detach", "HEAD"], cwd=destination)
    if checkout.returncode != 0:
        return checkout.stderr.strip() or "git checkout failed"

    return None


def overlay_git_worktree(
    source_repo: Path,
    destination: Path,
    excluded_paths: tuple[str, ...] = (),
) -> str | None:
    files = run_git(
        ["ls-files", "-z", "--cached", "--modified", "--deleted", "--others", "--exclude-standard"],
        cwd=source_repo,
    )
    if files.returncode != 0:
        return files.stderr.strip() or "git ls-files failed"

    for raw_path in files.stdout.split("\0"):
        if not raw_path or any(raw_path == path or raw_path.startswith(f"{path}/") for path in excluded_paths):
            continue

        source_path = source_repo / raw_path
        destination_path = destination / raw_path
        if not source_path.exists() and not source_path.is_symlink():
            if destination_path.exists() or destination_path.is_symlink():
                destination_path.unlink()
            continue

        destination_path.parent.mkdir(parents=True, exist_ok=True)
        if source_path.is_symlink():
            if destination_path.exists() or destination_path.is_symlink():
                destination_path.unlink()
            destination_path.symlink_to(os.readlink(source_path))
        elif source_path.is_file():
            shutil.copy2(source_path, destination_path)

    return None


def checkout_dev_environment(source_dev_environment: Path, destination: Path, revision: str) -> str | None:
    availability_error = ensure_git_revision_available(source_dev_environment, revision)
    if availability_error is not None:
        return availability_error

    clone = run_command(
        ["git", "clone", "--no-checkout", str(source_dev_environment), str(destination)],
        cwd=destination.parent,
    )
    if clone.returncode != 0:
        return clone.stderr.strip() or "git clone failed"

    run_git(["fetch", "origin", "refs/remotes/origin/main:refs/remotes/origin/main"], cwd=destination)

    checkout = run_git(["checkout", "--detach", revision], cwd=destination)
    if checkout.returncode != 0:
        return checkout.stderr.strip() or "git checkout failed"

    return None


def prepare_comparison_repo(
    source_repo: Path,
    source_dev_environment: Path,
    dev_environment_revision: str,
    destination: Path,
    *,
    overlay_local_dev_environment: bool = False,
) -> str | None:
    repo_error = clone_repo_at_head(source_repo, destination)
    if repo_error is not None:
        return repo_error

    overlay_error = overlay_git_worktree(source_repo, destination, excluded_paths=(".openads-dev-environment",))
    if overlay_error is not None:
        return overlay_error

    target_dev_environment = destination / ".openads-dev-environment"
    dev_environment_error = checkout_dev_environment(
        source_dev_environment,
        target_dev_environment,
        dev_environment_revision,
    )
    if dev_environment_error is not None:
        return dev_environment_error

    if overlay_local_dev_environment:
        return overlay_git_worktree(source_dev_environment, target_dev_environment)

    return None


def run_consistency_snapshot(
    repo_root: Path,
    check_ids: list[str],
) -> ConsistencyRunResult:
    checker = repo_root / ".openads-dev-environment" / "scripts" / "check_repository_consistency.py"
    command = [
        sys.executable,
        str(checker),
        "--repo-root",
        str(repo_root),
        "--only",
        ",".join(check_ids),
    ]
    result = subprocess.run(
        command,
        cwd=repo_root,
        check=False,
        stderr=subprocess.STDOUT,
        stdout=subprocess.PIPE,
        text=True,
    )
    return ConsistencyRunResult(
        returncode=result.returncode,
        results=parse_consistency_output(result.stdout),
        output=result.stdout,
    )


def compare_consistency_snapshots(
    repo_root: Path,
    source_dev_environment: Path,
    local_revision: str,
    remote_revision: str,
    check_ids: list[str],
) -> tuple[list[str], list[str], list[str], list[str]]:
    with tempfile.TemporaryDirectory(prefix="consistency-dev-env-compare-") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        local_repo = tmp_dir / "local"
        remote_repo = tmp_dir / "remote"

        local_error = prepare_comparison_repo(
            repo_root,
            source_dev_environment,
            local_revision,
            local_repo,
            overlay_local_dev_environment=True,
        )
        if local_error is not None:
            return [], [f"Failed to prepare local dev-environment snapshot: {local_error}"], [], []

        remote_error = prepare_comparison_repo(
            repo_root,
            source_dev_environment,
            remote_revision,
            remote_repo,
        )
        if remote_error is not None:
            return [], [f"Failed to prepare origin/main dev-environment snapshot: {remote_error}"], [], []

        try:
            local_checker = (
                local_repo / ".openads-dev-environment" / "scripts" / "check_repository_consistency.py"
            ).read_text()
            remote_checker = (
                remote_repo / ".openads-dev-environment" / "scripts" / "check_repository_consistency.py"
            ).read_text()
        except OSError as err:
            return [], [f"Failed to inspect comparison checker capabilities: {err}"], [], []

        def is_declared(checker_text: str, check_id: str) -> bool:
            return bool(re.search(rf'^\s*"{re.escape(check_id)}"\s*:', checker_text, re.MULTILINE))

        compared_check_ids = [
            check_id
            for check_id in check_ids
            if is_declared(local_checker, check_id) and is_declared(remote_checker, check_id)
        ]
        skipped_check_ids = [
            check_id for check_id in check_ids if check_id not in compared_check_ids
        ]
        if not compared_check_ids:
            return [], [], [], skipped_check_ids

        local_run = run_consistency_snapshot(local_repo, compared_check_ids)
        remote_run = run_consistency_snapshot(remote_repo, compared_check_ids)
    comparison_errors: list[str] = []
    if local_run.returncode == 2:
        comparison_errors.append("Local dev-environment consistency checker rejected the comparison arguments.")
    if remote_run.returncode == 2:
        comparison_errors.append("origin/main dev-environment consistency checker rejected the comparison arguments.")
    if comparison_errors:
        if local_run.output.strip():
            comparison_errors.append("local output:\n" + local_run.output.strip())
        if remote_run.output.strip():
            comparison_errors.append("origin/main output:\n" + remote_run.output.strip())
        return [], comparison_errors, compared_check_ids, skipped_check_ids

    differences: list[str] = []
    for check_id in compared_check_ids:
        local_result = local_run.results.get(check_id)
        remote_result = remote_run.results.get(check_id)
        if local_result is None or remote_result is None:
            missing = []
            if local_result is None:
                missing.append("local")
            if remote_result is None:
                missing.append("origin/main")
            differences.append(f"{check_id}: missing result in {', '.join(missing)} dev-environment run")
            continue

        local_passed, local_message = local_result
        remote_passed, remote_message = remote_result
        if local_passed == remote_passed:
            continue

        local_status = "PASS" if local_passed else "FAIL"
        remote_status = "PASS" if remote_passed else "FAIL"
        differences.append(
            f"{check_id}: local {local_status} ({local_message}); "
            f"origin/main {remote_status} ({remote_message})"
        )

    return differences, [], compared_check_ids, skipped_check_ids


def has_doxygen_description(member: ET.Element) -> bool:
    return any(
        bool(collect_element_text(member.find(tag_name)))
        for tag_name in ("briefdescription", "detaileddescription")
    )


def build_doxygen_function_signature(member: ET.Element) -> str:
    definition = normalize_whitespace(member.findtext("definition", default=""))
    if not definition:
        definition = normalize_whitespace(member.findtext("name", default=""))
    args_string = normalize_whitespace(member.findtext("argsstring", default=""))
    return f"{definition}{args_string}".strip() or "<unknown function>"


def build_doxygen_template_signature(member: ET.Element) -> str:
    return collect_element_text(member.find("templateparamlist"))


def get_doxygen_member_paths(member: ET.Element, repo_root: Path) -> list[Path]:
    location = member.find("location")
    if location is None:
        return []

    paths: list[Path] = []
    for attr_name in ("file", "declfile", "bodyfile"):
        path = resolve_path_from_doxygen(repo_root, location.attrib.get(attr_name))
        if path is None or path in paths:
            continue
        paths.append(path)
    return paths


def get_doxygen_primary_member_path(member: ET.Element, repo_root: Path) -> Path | None:
    location = member.find("location")
    if location is None:
        return None

    for attr_name in ("file", "declfile", "bodyfile"):
        path = resolve_path_from_doxygen(repo_root, location.attrib.get(attr_name))
        if path is not None:
            return path
    return None


def get_doxygen_member_locations(member: ET.Element, repo_root: Path) -> list[str]:
    location = member.find("location")
    if location is None:
        return []

    locations: list[str] = []
    for file_attr, line_attr in (("declfile", "declline"), ("bodyfile", "bodystart"), ("file", "line")):
        path = resolve_path_from_doxygen(repo_root, location.attrib.get(file_attr))
        if path is None:
            continue
        relative_path = path_to_repo_relative_string(repo_root, path)
        if relative_path is None:
            continue
        location_text = path_with_line(relative_path, location.attrib.get(line_attr))
        if location_text not in locations:
            locations.append(location_text)
    return locations


def is_cpp_header_path(path: str) -> bool:
    return Path(path).suffix in (".h", ".hpp", ".hh", ".hxx")


def is_cpp_source_path(path: str) -> bool:
    return Path(path).suffix in (".cpp", ".cc", ".cxx")


def function_group_matches(existing_paths: set[str], new_paths: set[str]) -> bool:
    if existing_paths.intersection(new_paths):
        return True

    existing_stems = {Path(path).stem for path in existing_paths}
    new_stems = {Path(path).stem for path in new_paths}
    if not existing_stems.intersection(new_stems):
        return False

    return (
        any(is_cpp_header_path(path) for path in existing_paths)
        and any(is_cpp_source_path(path) for path in new_paths)
    ) or (
        any(is_cpp_source_path(path) for path in existing_paths)
        and any(is_cpp_header_path(path) for path in new_paths)
    )


def build_cpp_function_check_detail(signature: str, locations: list[str]) -> str:
    if locations:
        return f"{', '.join(locations)}: {signature}"
    return signature


def check_cpp_code_has_doxygen_docs(ctx: CheckContext) -> CheckResult:
    try:
        tracked_files = git_tracked_files(ctx.repo_root)
    except RuntimeError as err:
        return CheckResult(
            check_id="cpp_code_has_doxygen_docs",
            name="Tracked C++ functions are documented for Doxygen",
            passed=False,
            message="Failed to list tracked files from git",
            details=[str(err)],
        )

    tracked_cpp_files = sorted(
        path.resolve() for path in tracked_files if path.suffix in CPP_EXTENSIONS and path.is_file()
    )
    if not tracked_cpp_files:
        return CheckResult(
            check_id="cpp_code_has_doxygen_docs",
            name="Tracked C++ functions are documented for Doxygen",
            passed=True,
            message="No tracked C++ files found",
            details=[],
        )

    doxygen_executable = shutil.which("doxygen")
    if doxygen_executable is None:
        return CheckResult(
            check_id="cpp_code_has_doxygen_docs",
            name="Tracked C++ functions are documented for Doxygen",
            passed=False,
            message='Required "doxygen" executable was not found in PATH',
            details=["Install Doxygen or run this check in CI where the consistency workflow installs it."],
        )

    base_doxyfile = Path(__file__).resolve().parents[1] / "Doxyfile"
    if not base_doxyfile.is_file():
        return CheckResult(
            check_id="cpp_code_has_doxygen_docs",
            name="Tracked C++ functions are documented for Doxygen",
            passed=False,
            message="Shared Doxygen base configuration file is missing",
            details=[str(base_doxyfile)],
        )

    tracked_cpp_file_set = set(tracked_cpp_files)
    with tempfile.TemporaryDirectory(prefix="consistency-doxygen-") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        output_dir = tmp_dir / "out"
        temp_doxyfile = tmp_dir / "Doxyfile"

        temp_doxyfile.write_text(
            read_text(base_doxyfile).rstrip()
            + "\n\n"
            + "# Overrides for repository consistency check\n"
            + f"INPUT = {build_doxygen_input_value(tracked_cpp_files)}\n"
            + f"OUTPUT_DIRECTORY = {quote_doxygen_value(str(output_dir))}\n"
            + "RECURSIVE = NO\n"
            + "GENERATE_HTML = NO\n"
            + "GENERATE_XML = YES\n"
            + "XML_OUTPUT = xml\n"
            + "EXTRACT_ALL = YES\n"
            + "EXTRACT_PRIVATE = YES\n",
            encoding="utf-8",
        )

        doxygen_result = run_command([doxygen_executable, str(temp_doxyfile)], cwd=ctx.repo_root)
        if doxygen_result.returncode != 0:
            details = []
            if doxygen_result.stdout.strip():
                details.append("stdout:\n" + doxygen_result.stdout.strip())
            if doxygen_result.stderr.strip():
                details.append("stderr:\n" + doxygen_result.stderr.strip())
            if not details:
                details.append("Doxygen exited with a non-zero status without output.")
            return CheckResult(
                check_id="cpp_code_has_doxygen_docs",
                name="Tracked C++ functions are documented for Doxygen",
                passed=False,
                message="Doxygen execution failed while checking C++ function documentation",
                details=details,
            )

        xml_dir = output_dir / "xml"
        if not xml_dir.is_dir():
            return CheckResult(
                check_id="cpp_code_has_doxygen_docs",
                name="Tracked C++ functions are documented for Doxygen",
                passed=False,
                message="Doxygen did not produce the expected XML output directory",
                details=[str(xml_dir)],
            )

        grouped_functions: dict[tuple[str, str], list[dict[str, object]]] = {}
        for xml_file in sorted(xml_dir.glob("*.xml")):
            if xml_file.name == "index.xml":
                continue

            root = ET.parse(xml_file).getroot()
            for member in root.findall(".//memberdef[@kind='function']"):
                signature = build_doxygen_function_signature(member)
                template_signature = build_doxygen_template_signature(member)
                primary_path = get_doxygen_primary_member_path(member, ctx.repo_root)
                member_paths = [
                    path for path in get_doxygen_member_paths(member, ctx.repo_root) if path in tracked_cpp_file_set
                ]
                if not member_paths and primary_path is not None and primary_path in tracked_cpp_file_set:
                    member_paths = [primary_path]

                primary_relative_path = path_to_repo_relative_string(ctx.repo_root, primary_path) or "<unknown file>"
                relative_paths = {
                    relative_path
                    for relative_path in (
                        path_to_repo_relative_string(ctx.repo_root, path) for path in member_paths
                    )
                    if relative_path is not None
                }
                member_locations = {
                    location
                    for location in get_doxygen_member_locations(member, ctx.repo_root)
                    if Path(location.split(":", 1)[0]).suffix in CPP_EXTENSIONS
                }
                if not relative_paths and primary_relative_path != "<unknown file>":
                    relative_paths.add(primary_relative_path)
                if not member_locations and primary_relative_path != "<unknown file>":
                    member_locations.add(primary_relative_path)

                key = (signature, template_signature)
                candidate_groups = grouped_functions.setdefault(key, [])
                group = next(
                    (
                        existing_group
                        for existing_group in candidate_groups
                        if function_group_matches(existing_group["relative_paths"], relative_paths)
                    ),
                    None,
                )
                if group is None:
                    group = {
                        "signature": signature,
                        "documented": False,
                        "locations": set(member_locations),
                        "relative_paths": set(relative_paths),
                    }
                    candidate_groups.append(group)

                group["documented"] = bool(group["documented"]) or has_doxygen_description(member)
                group["locations"].update(member_locations)
                group["relative_paths"].update(relative_paths)

        if not grouped_functions:
            return CheckResult(
                check_id="cpp_code_has_doxygen_docs",
                name="Tracked C++ functions are documented for Doxygen",
                passed=True,
                message="No C++ functions were discovered by Doxygen in tracked files",
                details=[],
            )

        offenders = []
        for group_list in grouped_functions.values():
            for group in group_list:
                if bool(group["documented"]):
                    continue
                offenders.append(
                    build_cpp_function_check_detail(
                        str(group["signature"]),
                        sorted(str(location) for location in group["locations"]),
                    )
                )

    if offenders:
        return CheckResult(
            check_id="cpp_code_has_doxygen_docs",
            name="Tracked C++ functions are documented for Doxygen",
            passed=False,
            message="Some tracked C++ functions are undocumented for Doxygen",
            details=sorted(offenders),
        )

    return CheckResult(
        check_id="cpp_code_has_doxygen_docs",
        name="Tracked C++ functions are documented for Doxygen",
        passed=True,
        message="All tracked C++ functions are documented for Doxygen",
        details=[],
    )


def discover_ros_package_dirs(repo_root: Path) -> list[Path]:
    package_dirs: list[Path] = []
    tracked_package_xmls = sorted(path for path in git_tracked_files(repo_root) if path.name == "package.xml")
    for pkg_xml in tracked_package_xmls:
        if pkg_xml.parent == repo_root or not pkg_xml.is_file():
            continue
        package_dirs.append(pkg_xml.parent)
    return package_dirs


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def get_ros_package_name(package_dir: Path) -> str | None:
    package_xml = package_dir / "package.xml"
    if not package_xml.is_file():
        return None

    try:
        root = ET.fromstring(read_text(package_xml))
    except ET.ParseError:
        return None

    name = normalize_whitespace(root.findtext("name", default=""))
    return name or None


def discover_ros_packages_by_name(repo_root: Path) -> dict[str, Path]:
    packages: dict[str, Path] = {}
    for package_dir in discover_ros_package_dirs(repo_root):
        package_name = get_ros_package_name(package_dir)
        if package_name:
            packages[package_name] = package_dir
    return packages


def generated_readme_paths(repo_root: Path) -> list[Path]:
    paths = {repo_root / "README.md"}
    paths.update(package_dir / "README.md" for package_dir in discover_ros_package_dirs(repo_root))
    return sorted(paths)


def snapshot_file_contents(paths: list[Path]) -> dict[Path, str]:
    return {path: read_text(path) if path.exists() else "" for path in paths}


def find_todo_lines(path: Path) -> list[str]:
    matches: list[str] = []
    for line_no, line in enumerate(read_text(path).splitlines(), start=1):
        if "TODO" not in line:
            continue
        matches.append(f"{line_no}: {line.strip()}")
    return matches


def build_unified_diff_text(old: str, new: str, path: Path, repo_root: Path) -> str:
    rel_path = path.relative_to(repo_root).as_posix()
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
        )
    ).rstrip()


def build_readme_diff_blocks(
    repo_root: Path,
    before_contents: dict[Path, str],
    after_contents: dict[Path, str],
) -> list[str]:
    diff_blocks: list[str] = []
    for path in sorted(set(before_contents) | set(after_contents)):
        old_content = before_contents.get(path, "")
        new_content = after_contents.get(path, "")
        if old_content == new_content:
            continue
        diff_text = build_unified_diff_text(old_content, new_content, path, repo_root)
        if diff_text:
            diff_blocks.append(diff_text)
    return diff_blocks


def has_cpp_node_evidence(text: str) -> bool:
    return bool(RE_CPP_NODE_PUBLIC.search(text) or RE_CPP_NODE_BASE_INIT.search(text))


def is_identifier_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def skip_string_literal(text: str, pos: int) -> int:
    quote = text[pos]
    i = pos + 1
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == quote:
            return i + 1
        i += 1
    return len(text)


def extract_matching_parenthesized(text: str, open_paren_idx: int) -> tuple[str, int] | None:
    if open_paren_idx >= len(text) or text[open_paren_idx] != "(":
        return None

    depth = 1
    i = open_paren_idx + 1
    while i < len(text):
        ch = text[i]
        if ch in ("'", '"'):
            i = skip_string_literal(text, i)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_paren_idx + 1 : i], i + 1
        i += 1
    return None


def extract_matching_bracketed(text: str, open_bracket_idx: int) -> tuple[str, int] | None:
    if open_bracket_idx >= len(text) or text[open_bracket_idx] != "[":
        return None

    depth = 1
    i = open_bracket_idx + 1
    while i < len(text):
        ch = text[i]
        if ch in ("'", '"'):
            i = skip_string_literal(text, i)
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return text[open_bracket_idx + 1 : i], i + 1
        i += 1
    return None


def split_first_argument(call_args: str) -> str | None:
    args = split_top_level_arguments(call_args)
    return args[0] if args else None


def split_top_level_arguments(call_args: str) -> list[str]:
    depth_paren = 0
    depth_bracket = 0
    depth_brace = 0
    depth_angle = 0
    i = 0
    start = 0
    parts: list[str] = []

    while i < len(call_args):
        ch = call_args[i]
        if ch in ("'", '"'):
            i = skip_string_literal(call_args, i)
            continue
        if ch == "(":
            depth_paren += 1
        elif ch == ")":
            depth_paren = max(0, depth_paren - 1)
        elif ch == "[":
            depth_bracket += 1
        elif ch == "]":
            depth_bracket = max(0, depth_bracket - 1)
        elif ch == "{":
            depth_brace += 1
        elif ch == "}":
            depth_brace = max(0, depth_brace - 1)
        elif ch == "<":
            depth_angle += 1
        elif ch == ">":
            depth_angle = max(0, depth_angle - 1)
        elif (
            ch == ","
            and depth_paren == 0
            and depth_bracket == 0
            and depth_brace == 0
            and depth_angle == 0
        ):
            part = call_args[start:i].strip()
            if part:
                parts.append(part)
            start = i + 1
        i += 1

    tail = call_args[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def find_call_args(text: str, function_name: str) -> list[tuple[int, str]]:
    results: list[tuple[int, str]] = []
    search_from = 0
    name_len = len(function_name)

    while True:
        idx = text.find(function_name, search_from)
        if idx < 0:
            break
        search_from = idx + name_len

        before = text[idx - 1] if idx > 0 else ""
        after = text[idx + name_len] if idx + name_len < len(text) else ""
        if (before and is_identifier_char(before)) or (after and is_identifier_char(after)):
            continue

        j = idx + name_len
        while j < len(text) and text[j].isspace():
            j += 1

        # Skip template arguments: create_subscription<MsgT>(...)
        if j < len(text) and text[j] == "<":
            depth = 1
            j += 1
            while j < len(text) and depth > 0:
                ch = text[j]
                if ch in ("'", '"'):
                    j = skip_string_literal(text, j)
                    continue
                if ch == "<":
                    depth += 1
                elif ch == ">":
                    depth -= 1
                j += 1
            while j < len(text) and text[j].isspace():
                j += 1

        if j >= len(text) or text[j] != "(":
            continue

        extracted = extract_matching_parenthesized(text, j)
        if extracted is None:
            continue
        args_text, _ = extracted
        results.append((idx, args_text))

    return results


def unquote_string_literal(literal: str) -> str:
    stripped = literal.strip()
    quote_idx_single = stripped.find("'")
    quote_idx_double = stripped.find('"')
    quote_idx = -1
    quote_char = ""

    if quote_idx_single == -1:
        quote_idx = quote_idx_double
        quote_char = '"'
    elif quote_idx_double == -1:
        quote_idx = quote_idx_single
        quote_char = "'"
    else:
        quote_idx = min(quote_idx_single, quote_idx_double)
        quote_char = stripped[quote_idx]

    if quote_idx < 0:
        return stripped
    end_idx = stripped.rfind(quote_char)
    if end_idx <= quote_idx:
        return stripped
    return stripped[quote_idx + 1 : end_idx]


def collect_literal_comm_names(text: str, call_specs: dict[str, int], *, cpp: bool) -> set[str]:
    literal_matcher = RE_CPP_STRING_LITERAL if cpp else RE_PY_STRING_LITERAL
    topics: set[str] = set()

    for call_name, arg_index in call_specs.items():
        for _, args_text in find_call_args(text, call_name):
            args = split_top_level_arguments(args_text)
            if len(args) <= arg_index:
                continue
            topic_arg = args[arg_index]
            if not literal_matcher.fullmatch(topic_arg):
                continue
            topics.add(unquote_string_literal(topic_arg))
    return topics


def extract_remappable_topics_from_launch(launch_text: str) -> set[str]:
    marker = "remappable_topics"
    marker_idx = launch_text.find(marker)
    if marker_idx < 0:
        return set()

    equal_idx = launch_text.find("=", marker_idx)
    if equal_idx < 0:
        return set()

    bracket_idx = launch_text.find("[", equal_idx)
    if bracket_idx < 0:
        return set()

    extracted = extract_matching_bracketed(launch_text, bracket_idx)
    if extracted is None:
        return set()

    list_body, _ = extracted
    topics: set[str] = set()
    for _, declare_args in find_call_args(list_body, "DeclareLaunchArgument"):
        default_match = RE_KEYWORD_DEFAULT_VALUE.search(declare_args)
        if not default_match:
            continue
        topics.add(unquote_string_literal(default_match.group(1)))
    return topics


def extract_keyword_string_argument(call_args: str, keyword: str) -> str | None:
    for arg in split_top_level_arguments(call_args):
        if "=" not in arg:
            continue
        raw_key, raw_value = arg.split("=", 1)
        if raw_key.strip() != keyword:
            continue
        value = raw_value.strip()
        if not RE_PY_STRING_LITERAL.fullmatch(value):
            return None
        return unquote_string_literal(value)
    return None


def extract_launch_node_specs(launch_text: str) -> list[tuple[str, str]]:
    node_specs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    for _, node_args in find_call_args(launch_text, "Node"):
        package_name = extract_keyword_string_argument(node_args, "package")
        executable = extract_keyword_string_argument(node_args, "executable")
        if package_name is None or executable is None:
            continue

        spec = (package_name, executable)
        if spec in seen:
            continue
        seen.add(spec)
        node_specs.append(spec)

    return node_specs


def discover_default_launch_files_for_package(package_dir: Path) -> list[Path]:
    launch_dir = package_dir / "launch"
    if not launch_dir.is_dir():
        return []

    package_name = get_ros_package_name(package_dir)
    if not package_name:
        return []

    preferred_names = [
        f"{package_name}_launch.py",
        f"{package_name}.launch.py",
    ]
    preferred_matches = [launch_dir / name for name in preferred_names if (launch_dir / name).is_file()]
    if preferred_matches:
        return preferred_matches

    launch_files = sorted(launch_dir.glob("*.py"))
    if len(launch_files) == 1:
        return launch_files

    return []


def find_node_source_files_for_executable(package_dir: Path, executable: str) -> list[Path]:
    matches: list[Path] = []
    package_name = get_ros_package_name(package_dir)

    candidate_paths = [
        package_dir / "src" / f"{executable}.cpp",
        package_dir / "src" / f"{executable}.cc",
        package_dir / "src" / f"{executable}.cxx",
        package_dir / "src" / f"{executable}.py",
        package_dir / "scripts" / f"{executable}.py",
    ]
    if package_name:
        package_module = package_name.replace("-", "_")
        candidate_paths.extend(
            [
                package_dir / package_module / f"{executable}.py",
                package_dir / package_name / f"{executable}.py",
            ]
        )

    for candidate in candidate_paths:
        if candidate.is_file() and candidate not in matches:
            matches.append(candidate)
    return matches


def collect_declared_comm_names_from_source_files(source_files: list[Path]) -> set[str]:
    cpp_call_specs = {
        "create_publisher": 0,
        "create_subscription": 0,
        "create_service": 0,
        "create_client": 0,
    }
    py_call_specs = {
        "create_publisher": 0,
        "create_subscription": 0,
        "create_service": 1,
        "create_client": 1,
    }

    declared_topics: set[str] = set()
    for source_file in source_files:
        text = read_text(source_file)
        if source_file.suffix == ".py":
            if not (RE_PY_RCLPY_HINT.search(text) and RE_PY_NODE_CLASS.search(text)):
                continue
            declared_topics.update(collect_literal_comm_names(text, py_call_specs, cpp=False))
            continue

        if has_cpp_node_evidence(text):
            declared_topics.update(collect_literal_comm_names(text, cpp_call_specs, cpp=True))

    return declared_topics


def is_allowed_special_ros_topic(topic_name: str) -> bool:
    return topic_name in SPECIAL_TOPICS


def check_ros_pubsub_topics_private_namespace(ctx: CheckContext) -> CheckResult:
    failing_calls: list[str] = []
    cpp_call_specs = {
        "create_publisher": 0,
        "create_subscription": 0,
        "create_service": 0,
        "create_client": 0,
    }
    py_call_specs = {
        "create_publisher": 0,
        "create_subscription": 0,
        "create_service": 1,
        "create_client": 1,
    }

    for pkg_dir in discover_ros_package_dirs(ctx.repo_root):
        cpp_files = sorted([p for p in pkg_dir.rglob("*") if p.suffix in CPP_EXTENSIONS and p.is_file()])
        py_files = sorted([p for p in pkg_dir.rglob("*") if p.suffix == PYTHON_EXTENSION and p.is_file()])

        for path in cpp_files:
            text = read_text(path)
            if not has_cpp_node_evidence(text):
                continue

            for call_name, arg_index in cpp_call_specs.items():
                for call_idx, args_text in find_call_args(text, call_name):
                    args = split_top_level_arguments(args_text)
                    if len(args) <= arg_index:
                        continue
                    topic_arg = args[arg_index]
                    if not RE_CPP_STRING_LITERAL.fullmatch(topic_arg):
                        continue

                    topic_name = unquote_string_literal(topic_arg)
                    if is_allowed_special_ros_topic(topic_name) or topic_name.startswith("~/"):
                        continue
                    line = text.count("\n", 0, call_idx) + 1
                    failing_calls.append(
                        f"{path.relative_to(ctx.repo_root)}:{line} {call_name} topic '{topic_name}'"
                    )

        for path in py_files:
            text = read_text(path)
            if not RE_PY_RCLPY_HINT.search(text) or not RE_PY_NODE_CLASS.search(text):
                continue

            for call_name, arg_index in py_call_specs.items():
                for call_idx, args_text in find_call_args(text, call_name):
                    args = split_top_level_arguments(args_text)
                    if len(args) <= arg_index:
                        continue
                    topic_arg = args[arg_index]
                    if not RE_PY_STRING_LITERAL.fullmatch(topic_arg):
                        continue

                    topic_name = unquote_string_literal(topic_arg)
                    if is_allowed_special_ros_topic(topic_name) or topic_name.startswith("~/"):
                        continue
                    line = text.count("\n", 0, call_idx) + 1
                    failing_calls.append(
                        f"{path.relative_to(ctx.repo_root)}:{line} {call_name} topic '{topic_name}'"
                    )

    if failing_calls:
        return CheckResult(
            check_id="ros_pubsub_topics_private_namespace",
            name="ROS pub/sub topics use private namespace",
            passed=False,
            message=(
                "Some create_publisher/create_subscription/create_service/create_client calls use "
                "string-literal names "
                "outside private namespace '~/...'"
            ),
            details=sorted(failing_calls),
        )

    return CheckResult(
        check_id="ros_pubsub_topics_private_namespace",
        name="ROS pub/sub topics use private namespace",
        passed=True,
        message=(
            "All checkable create_publisher/create_subscription/create_service/create_client "
            "string-literal names "
            "use private namespace '~/...'"
        ),
        details=[],
    )


def check_default_launch_remappable_topics_cover_node_pubsub(ctx: CheckContext) -> CheckResult:
    package_dirs = discover_ros_package_dirs(ctx.repo_root)
    launch_files: list[Path] = []
    for package_dir in package_dirs:
        launch_files.extend(discover_default_launch_files_for_package(package_dir))

    if not launch_files:
        return CheckResult(
            check_id="default_launch_remappable_topics_cover_node_pubsub",
            name="Default launch remappable topics cover node pub/sub topics",
            passed=True,
            message="No default ROS package launch files with remappable topic coverage to check",
            details=[],
        )

    failures: list[str] = []
    packages_by_name = discover_ros_packages_by_name(ctx.repo_root)

    for launch_file in sorted(set(launch_files)):
        launch_text = read_text(launch_file)
        remappable_topics = extract_remappable_topics_from_launch(launch_text)
        node_specs = extract_launch_node_specs(launch_text)

        for package_name, executable in node_specs:
            package_dir = packages_by_name.get(package_name)
            if package_dir is None:
                continue

            source_files = find_node_source_files_for_executable(package_dir, executable)
            if not source_files:
                continue

            declared_topics = collect_declared_comm_names_from_source_files(source_files)
            if not declared_topics:
                continue

            if not remappable_topics:
                failures.append(
                    f"{launch_file.relative_to(ctx.repo_root)} ({package_name}/{executable}): "
                    "no remappable_topics defaults found"
                )
                continue

            missing_topics = sorted(topic for topic in declared_topics if topic not in remappable_topics)
            if missing_topics:
                failures.append(
                    f"{launch_file.relative_to(ctx.repo_root)} ({package_name}/{executable}): missing "
                    + ", ".join(missing_topics)
                )

    if failures:
        return CheckResult(
            check_id="default_launch_remappable_topics_cover_node_pubsub",
            name="Default launch remappable topics cover node pub/sub topics",
            passed=False,
            message=(
                "Some default launch files do not list launched node pub/sub/service names in "
                "remappable_topics"
            ),
            details=failures,
        )

    return CheckResult(
        check_id="default_launch_remappable_topics_cover_node_pubsub",
        name="Default launch remappable topics cover node pub/sub topics",
        passed=True,
        message=(
            "All checkable launched node pub/sub/service names are listed in default launch "
            "remappable_topics"
        ),
        details=[],
    )


def check_no_top_level_package_xml(ctx: CheckContext) -> CheckResult:
    pkg_xml = ctx.repo_root / "package.xml"
    if pkg_xml.exists():
        return CheckResult(
            check_id="no_top_level_package_xml",
            name="No top-level package.xml",
            passed=False,
            message=f"Top-level package.xml exists: {pkg_xml.resolve()}",
            details=[str(pkg_xml.resolve())],
        )

    return CheckResult(
        check_id="no_top_level_package_xml",
        name="No top-level package.xml",
        passed=True,
        message="No package.xml found on repository top-level",
        details=[],
    )


def check_top_level_license(ctx: CheckContext) -> CheckResult:
    license_path = ctx.repo_root / "LICENSE"
    if not license_path.is_file():
        return CheckResult(
            check_id="top_level_license",
            name='Top-level "LICENSE" file specifies a license',
            passed=False,
            message='Top-level "LICENSE" file is missing',
            details=[str(license_path.relative_to(ctx.repo_root))],
        )

    license_text = read_text(license_path).strip()
    if not license_text:
        return CheckResult(
            check_id="top_level_license",
            name='Top-level "LICENSE" file specifies a license',
            passed=False,
            message='Top-level "LICENSE" file is empty',
            details=[str(license_path.relative_to(ctx.repo_root))],
        )

    if has_todo_placeholder(license_text):
        return CheckResult(
            check_id="top_level_license",
            name='Top-level "LICENSE" file specifies a license',
            passed=False,
            message='Top-level "LICENSE" file contains a TODO/TBD placeholder instead of license text',
            details=[str(license_path.relative_to(ctx.repo_root))],
        )

    return CheckResult(
        check_id="top_level_license",
        name='Top-level "LICENSE" file specifies a license',
        passed=True,
        message='Top-level "LICENSE" file exists and contains non-placeholder license text',
        details=[],
    )


def check_source_files_have_copyright_notice(ctx: CheckContext) -> CheckResult:
    try:
        tracked_files = git_tracked_files(ctx.repo_root)
    except RuntimeError as err:
        return CheckResult(
            check_id="source_files_have_copyright_notice",
            name="Tracked .cpp/.hpp/.py files include copyright and license notice",
            passed=False,
            message="Failed to list tracked files from git",
            details=[str(err)],
        )

    offenders: list[str] = []
    for path in tracked_files:
        if path.suffix not in COPYRIGHT_HEADER_EXTENSIONS:
            continue
        if not path.is_file():
            continue

        text = read_text(path)
        header_window = "\n".join(text.splitlines()[:6])
        issues: list[str] = []
        if not RE_COPYRIGHT_HEADER.search(header_window):
            issues.append("missing copyright notice")

        license_notice = extract_header_license_notice(header_window)
        if not license_notice:
            issues.append("missing license notice")
        elif has_todo_placeholder(license_notice):
            issues.append("license notice contains TODO/TBD placeholder")

        if issues:
            offenders.append(f"{path.relative_to(ctx.repo_root)}: {'; '.join(issues)}")

    if offenders:
        return CheckResult(
            check_id="source_files_have_copyright_notice",
            name="Tracked .cpp/.hpp/.py files include copyright and license notice",
            passed=False,
            message=(
                "Some tracked .cpp/.hpp/.py files are missing a copyright notice "
                "and/or expected SPDX identifier near the top of the file"
            ),
            details=sorted(offenders),
        )

    return CheckResult(
        check_id="source_files_have_copyright_notice",
        name="Tracked .cpp/.hpp/.py files include copyright and license notice",
        passed=True,
        message="All tracked .cpp/.hpp/.py files include non-placeholder copyright and license notices",
        details=[],
    )


def check_ros_nodes_have_parameter_loader(ctx: CheckContext) -> CheckResult:
    offending: list[str] = []

    for pkg_dir in discover_ros_package_dirs(ctx.repo_root):
        cpp_files = sorted([p for p in pkg_dir.rglob("*") if p.suffix in CPP_EXTENSIONS and p.is_file()])
        py_files = sorted([p for p in pkg_dir.rglob("*") if p.suffix == PYTHON_EXTENSION and p.is_file()])

        cpp_texts: dict[Path, str] = {path: read_text(path) for path in cpp_files}

        cpp_symbol_files = {
            path for path, text in cpp_texts.items() if RE_CPP_DECLARE_AND_LOAD.search(text)
        }

        for path, text in cpp_texts.items():
            if not has_cpp_node_evidence(text):
                continue

            if path in cpp_symbol_files:
                continue

            stem_matches = [cand for cand in cpp_symbol_files if cand.stem == path.stem]
            if stem_matches:
                continue

            offending.append(str(path.relative_to(ctx.repo_root)))

        for path in py_files:
            text = read_text(path)
            if not RE_PY_RCLPY_HINT.search(text):
                continue
            if not RE_PY_NODE_CLASS.search(text):
                continue
            if not RE_PY_DECLARE_AND_LOAD.search(text):
                offending.append(str(path.relative_to(ctx.repo_root)))

    if offending:
        return CheckResult(
            check_id="ros_nodes_have_parameter_loader",
            name="ROS nodes define parameter loader helper",
            passed=False,
            message=(
                "Some ROS node files do not provide required parameter loader "
                "function (declareAndLoadParameter / declare_and_load_parameter)"
            ),
            details=sorted(offending),
        )

    return CheckResult(
        check_id="ros_nodes_have_parameter_loader",
        name="ROS nodes define parameter loader helper",
        passed=True,
        message="All detected ROS node files provide required parameter loader helper",
        details=[],
    )


def check_ros_cmake_has_required_lint_block(ctx: CheckContext) -> CheckResult:
    offenders: list[str] = []

    for pkg_dir in discover_ros_package_dirs(ctx.repo_root):
        cmake_lists = pkg_dir / "CMakeLists.txt"
        if not cmake_lists.is_file():
            continue

        cmake_text = read_text(cmake_lists).replace("\r\n", "\n")
        if not RE_CMAKE_TARGET_DECL.search(cmake_text):
            continue

        if EXPECTED_CMAKE_LINT_LINES not in cmake_text:
            offenders.append(str(cmake_lists.relative_to(ctx.repo_root)))

    if offenders:
        return CheckResult(
            check_id="ros_cmake_has_required_lint_block",
            name="ROS CMake packages with targets include required lint block",
            passed=False,
            message=(
                "Some ROS CMake packages with add_executable/add_library targets "
                "do not contain the exact required lint lines"
            ),
            details=sorted(offenders),
        )

    return CheckResult(
        check_id="ros_cmake_has_required_lint_block",
        name="ROS CMake packages with targets include required lint block",
        passed=True,
        message=(
            "All ROS CMake packages with add_executable/add_library targets "
            "contain the exact required lint lines"
        ),
        details=[],
    )


def check_ros_packagexml_has_required_testdepends(ctx: CheckContext) -> CheckResult:
    offenders: list[str] = []

    for pkg_dir in discover_ros_package_dirs(ctx.repo_root):
        package_xml = pkg_dir / "package.xml"
        if not package_xml.is_file():
            continue
        package_xml_text = read_text(package_xml).replace("\r\n", "\n")
        if EXPECTED_PACKAGEXML_TESTDEPENDS not in package_xml_text:
            offenders.append(str(package_xml.relative_to(ctx.repo_root)))

    if offenders:
        return CheckResult(
            check_id="ros_packagexml_has_required_testdepends",
            name="ROS packages include required package.xml test_depend block",
            passed=False,
            message=(
                "Some ROS packages "
                "do not contain the exact required package.xml test_depend lines"
            ),
            details=sorted(offenders),
        )

    return CheckResult(
        check_id="ros_packagexml_has_required_testdepends",
        name="ROS packages include required package.xml test_depend block",
        passed=True,
        message=(
            "All ROS packages "
            "contain the exact required package.xml test_depend lines"
        ),
        details=[],
    )


def check_ros_packagexml_has_required_metadata(ctx: CheckContext) -> CheckResult:
    offenders: list[str] = []

    for pkg_dir in discover_ros_package_dirs(ctx.repo_root):
        package_xml = pkg_dir / "package.xml"
        rel_path = str(package_xml.relative_to(ctx.repo_root))

        try:
            root = ET.fromstring(read_text(package_xml))
        except ET.ParseError as err:
            offenders.append(f"{rel_path}: invalid XML ({err})")
            continue

        package_name = (root.findtext("name") or "").strip()
        if not package_name:
            offenders.append(f"{rel_path}: missing <name>...</name>")

        version = (root.findtext("version") or "").strip()
        if not version:
            offenders.append(f"{rel_path}: missing <version>...</version>")
        elif version == "0.0.0":
            offenders.append(f"{rel_path}: contains placeholder <version>0.0.0</version>")

        description = (root.findtext("description") or "").strip()
        if not description:
            offenders.append(f"{rel_path}: missing <description>...</description>")

        licenses = [(license_tag.text or "").strip() for license_tag in root.findall("license")]
        if not any(licenses):
            offenders.append(f"{rel_path}: missing <license>...</license>")
        if any(value == "TODO" for value in licenses):
            offenders.append(f"{rel_path}: contains placeholder <license>TODO</license>")

        maintainers = [
            ((maintainer.text or "").strip(), (maintainer.get("email") or "").strip())
            for maintainer in root.findall("maintainer")
        ]
        if not any(name and email for name, email in maintainers):
            offenders.append(f'{rel_path}: missing <maintainer email="...">...</maintainer>')
        if any(name == "TODO" and email == "todo@TODO.com" for name, email in maintainers):
            offenders.append(
                f'{rel_path}: contains placeholder <maintainer email="todo@TODO.com">TODO</maintainer>'
            )

        authors = [
            ((author.text or "").strip(), (author.get("email") or "").strip())
            for author in root.findall("author")
        ]
        if not any(name and email for name, email in authors):
            offenders.append(f'{rel_path}: missing <author email="...">...</author>')
        if any(name == "TODO" and email == "todo@TODO.com" for name, email in authors):
            offenders.append(
                f'{rel_path}: contains placeholder <author email="todo@TODO.com">TODO</author>'
            )

    if offenders:
        return CheckResult(
            check_id="ros_packagexml_has_required_metadata",
            name="ROS packages include required package.xml metadata",
            passed=False,
            message=(
                "Some ROS packages are missing required package.xml metadata "
                "or still contain TODO placeholders"
            ),
            details=sorted(offenders),
        )

    return CheckResult(
        check_id="ros_packagexml_has_required_metadata",
        name="ROS packages include required package.xml metadata",
        passed=True,
        message="All ROS packages contain required package.xml metadata without TODO placeholders",
        details=[],
    )

def check_required_top_level_symlinks(ctx: CheckContext) -> CheckResult:
    expected_links = {
        ".devcontainer": ".openads-dev-environment/.devcontainer/",
        ".vscode": ".openads-dev-environment/.vscode/",
        ".pre-commit-config.yaml": ".openads-dev-environment/.pre-commit-config.yaml",
    }

    errors: list[str] = []

    for link_name, expected_target in expected_links.items():
        link_path = ctx.repo_root / link_name

        if not link_path.exists() and not link_path.is_symlink():
            errors.append(f"{link_name}: missing")
            continue

        if not link_path.is_symlink():
            errors.append(f"{link_name}: exists but is not a symlink")
            continue

        actual_target = os.readlink(link_path)
        normalized_actual_target = actual_target.rstrip("/")
        normalized_expected_target = expected_target.rstrip("/")
        if normalized_actual_target != normalized_expected_target:
            errors.append(
                f"{link_name}: target mismatch (expected '{expected_target}', got '{actual_target}')"
            )

    if errors:
        return CheckResult(
            check_id="required_top_level_symlinks",
            name="Required top-level symlinks",
            passed=False,
            message="Required top-level symlinks are missing or incorrect",
            details=errors,
        )

    return CheckResult(
        check_id="required_top_level_symlinks",
        name="Required top-level symlinks",
        passed=True,
        message="All required top-level symlinks exist with expected targets",
        details=[],
    )


def check_required_root_ci_workflows(ctx: CheckContext) -> CheckResult:
    required_workflows = (
        "compose-oci.yml",
        "consistency.yml",
        "docker-ros.yml",
        "docs.yml",
        "ghcr-cleanup.yml",
        "helm-oci.yml",
    )
    workflows_dir = ctx.repo_root / ".github" / "workflows"

    missing = [
        str((workflows_dir / workflow).relative_to(ctx.repo_root))
        for workflow in required_workflows
        if not (workflows_dir / workflow).is_file()
    ]

    if missing:
        return CheckResult(
            check_id="required_root_ci_workflows",
            name="Required root CI workflow files",
            passed=False,
            message="Required root CI workflow files are missing",
            details=missing,
        )

    return CheckResult(
        check_id="required_root_ci_workflows",
        name="Required root CI workflow files",
        passed=True,
        message="All required root CI workflow files are present",
        details=[],
    )


def check_root_ci_workflows_match_templates(ctx: CheckContext) -> CheckResult:
    workflow_files = (
        "compose-oci.yml",
        "consistency.yml",
        "docs.yml",
        "ghcr-cleanup.yml",
        "helm-oci.yml",
    )
    root_workflows_dir = ctx.repo_root / ".github" / "workflows"
    template_workflows_dir = (
        ctx.repo_root / ".openads-dev-environment" / ".github" / "workflow_calls"
    )

    errors: list[str] = []
    for workflow_name in workflow_files:
        root_path = root_workflows_dir / workflow_name
        template_path = template_workflows_dir / workflow_name

        if not root_path.is_file():
            errors.append(f"missing root workflow: {root_path.relative_to(ctx.repo_root)}")
            continue
        if not template_path.is_file():
            errors.append(f"missing workflow template: {template_path.relative_to(ctx.repo_root)}")
            continue

        missing_line = find_missing_template_line(read_text(root_path), read_text(template_path))
        if missing_line is not None:
            line_no, line_text = missing_line
            errors.append(
                "missing template line "
                f"{line_no} ({line_text!r}): {root_path.relative_to(ctx.repo_root)} does not include all lines from "
                f"{template_path.relative_to(ctx.repo_root)}"
            )

    if errors:
        return CheckResult(
            check_id="root_ci_workflows_match_templates",
            name="Root CI workflows include workflow_call template lines",
            passed=False,
            message=(
                "Root CI workflows (excluding docker-ros.yml) do not include all lines from "
                "workflow_call templates"
            ),
            details=errors,
        )

    return CheckResult(
        check_id="root_ci_workflows_match_templates",
        name="Root CI workflows include workflow_call template lines",
        passed=True,
        message=(
            "Root CI workflows (excluding docker-ros.yml) include all lines from "
            "workflow_call templates"
        ),
        details=[],
    )


def check_dev_environment_at_remote_main(ctx: CheckContext) -> CheckResult:
    submodule_dir = ctx.repo_root / ".openads-dev-environment"

    if not submodule_dir.exists() or not submodule_dir.is_dir():
        return CheckResult(
            check_id="dev_environment_at_remote_main",
            name=".openads-dev-environment matches origin/main",
            passed=False,
            message=".openads-dev-environment directory is missing",
            details=[str(submodule_dir)],
        )

    git_dir_check = run_git(["rev-parse", "--git-dir"], cwd=submodule_dir)
    if git_dir_check.returncode != 0:
        return CheckResult(
            check_id="dev_environment_at_remote_main",
            name=".openads-dev-environment matches origin/main",
            passed=False,
            message=".openads-dev-environment is not a git repository",
            details=[git_dir_check.stderr.strip() or "git metadata missing"],
        )

    local_head = run_git(["rev-parse", "HEAD"], cwd=submodule_dir)
    if local_head.returncode != 0:
        return CheckResult(
            check_id="dev_environment_at_remote_main",
            name=".openads-dev-environment matches origin/main",
            passed=False,
            message="Failed to resolve local .openads-dev-environment HEAD",
            details=[local_head.stderr.strip() or "unknown error"],
        )

    remote_main = run_git(["ls-remote", "origin", "refs/heads/main"], cwd=submodule_dir)
    if remote_main.returncode != 0:
        return CheckResult(
            check_id="dev_environment_at_remote_main",
            name=".openads-dev-environment matches origin/main",
            passed=False,
            message="Failed to query remote origin/main for .openads-dev-environment",
            details=[remote_main.stderr.strip() or "unknown error"],
        )

    remote_line = remote_main.stdout.strip().splitlines()
    if not remote_line:
        return CheckResult(
            check_id="dev_environment_at_remote_main",
            name=".openads-dev-environment matches origin/main",
            passed=False,
            message="Remote origin/main ref was not found",
            details=["git ls-remote returned no refs for refs/heads/main"],
        )

    remote_hash = remote_line[0].split()[0]
    local_hash = local_head.stdout.strip()

    if local_hash != remote_hash:
        comparison_check_ids = [
            check_id for check_id in ctx.selected_check_ids if check_id != "dev_environment_at_remote_main"
        ]
        base_details = [f"local HEAD : {local_hash}", f"origin/main: {remote_hash}"]

        if not comparison_check_ids:
            return CheckResult(
                check_id="dev_environment_at_remote_main",
                name=".openads-dev-environment matches origin/main",
                passed=True,
                message=(
                    "Submodule HEAD differs from remote origin/main, but no other selected checks "
                    "are available for comparison"
                ),
                details=base_details,
            )

        (
            differences, comparison_errors, compared_check_ids, skipped_check_ids
        ) = compare_consistency_snapshots(
            ctx.repo_root,
            submodule_dir,
            local_hash,
            remote_hash,
            comparison_check_ids,
        )
        if comparison_errors:
            return CheckResult(
                check_id="dev_environment_at_remote_main",
                name=".openads-dev-environment matches origin/main",
                passed=False,
                message="Submodule HEAD differs from remote origin/main and comparison could not be completed",
                details=base_details + comparison_errors,
            )

        comparison_details: list[str] = []
        if compared_check_ids:
            comparison_details.append(f"Compared checks: {', '.join(compared_check_ids)}")
        if skipped_check_ids:
            comparison_details.append(
                f"Skipped cross-version checks not supported by both revisions: {', '.join(skipped_check_ids)}"
            )
        if differences:
            return CheckResult(
                check_id="dev_environment_at_remote_main",
                name=".openads-dev-environment matches origin/main",
                passed=False,
                message=(
                    "Submodule HEAD differs from remote origin/main and selected check outcomes differ"
                ),
                details=base_details
                + [
                    *comparison_details,
                    "Outcome differences:\n" + "\n".join(f"- {difference}" for difference in differences),
                ],
            )

        return CheckResult(
            check_id="dev_environment_at_remote_main",
            name=".openads-dev-environment matches origin/main",
            passed=True,
            message=(
                "Submodule HEAD differs from remote origin/main, but selected check outcomes match"
                if compared_check_ids
                else "Submodule HEAD differs from remote origin/main, but selected checks are not "
                "available in both revisions"
            ),
            details=base_details + comparison_details,
        )

    return CheckResult(
        check_id="dev_environment_at_remote_main",
        name=".openads-dev-environment matches origin/main",
        passed=True,
        message="Submodule HEAD matches remote origin/main",
        details=[],
    )


def check_readme_generator_is_idempotent(ctx: CheckContext) -> CheckResult:
    generator_script = ctx.repo_root / ".openads-dev-environment" / "scripts" / "generate_readme.py"
    if not generator_script.exists():
        return CheckResult(
            check_id="readme_generator_is_idempotent",
            name="README generator produces no git changes",
            passed=False,
            message="README generator script is missing",
            details=[str(generator_script)],
        )

    readme_paths = generated_readme_paths(ctx.repo_root)
    before_readme_contents = snapshot_file_contents(readme_paths)

    try:
        before = git_status_porcelain(ctx.repo_root)
    except RuntimeError as err:
        return CheckResult(
            check_id="readme_generator_is_idempotent",
            name="README generator produces no git changes",
            passed=False,
            message="Failed to snapshot git status before running README generator",
            details=[str(err)],
        )

    run_result = run_command(
        [sys.executable, str(generator_script), str(ctx.repo_root)],
        cwd=ctx.repo_root,
    )
    if run_result.returncode != 0:
        details: list[str] = [f"exit code: {run_result.returncode}"]
        if run_result.stderr.strip():
            details.append(f"stderr: {run_result.stderr.strip()}")
        if run_result.stdout.strip():
            details.append(f"stdout: {run_result.stdout.strip()}")
        return CheckResult(
            check_id="readme_generator_is_idempotent",
            name="README generator produces no git changes",
            passed=False,
            message="README generator execution failed",
            details=details,
        )

    try:
        after = git_status_porcelain(ctx.repo_root)
    except RuntimeError as err:
        return CheckResult(
            check_id="readme_generator_is_idempotent",
            name="README generator produces no git changes",
            passed=False,
            message="Failed to snapshot git status after running README generator",
            details=[str(err)],
        )

    after_readme_contents = snapshot_file_contents(readme_paths)
    readme_diff_blocks = build_readme_diff_blocks(
        ctx.repo_root,
        before_readme_contents,
        after_readme_contents,
    )

    if before != after or readme_diff_blocks:
        before_set = set(before)
        after_set = set(after)
        added = sorted(after_set - before_set)
        removed = sorted(before_set - after_set)
        details: list[str] = []
        if readme_diff_blocks:
            details.append("README diffs:")
            details.extend(readme_diff_blocks)
        if added:
            details.append("Added git status entries:")
            details.extend([f"+ {line}" for line in added])
        if removed:
            details.append("Removed git status entries:")
            details.extend([f"- {line}" for line in removed])
        if readme_diff_blocks and before != after:
            message = "Running README generator changed README content and git status"
        elif readme_diff_blocks:
            message = "Running README generator changed README content"
        else:
            message = "Running README generator changed git status"
        return CheckResult(
            check_id="readme_generator_is_idempotent",
            name="README generator produces no git changes",
            passed=False,
            message=message,
            details=details or ["git status changed (unable to compute detailed diff)"],
        )

    return CheckResult(
        check_id="readme_generator_is_idempotent",
        name="README generator produces no git changes",
        passed=True,
        message="README generator did not change git status",
        details=[],
    )


def check_compose_generator_is_idempotent(ctx: CheckContext) -> CheckResult:
    generator_script = ctx.repo_root / ".openads-dev-environment" / "scripts" / "generate_compose.py"
    if not generator_script.exists():
        return CheckResult(
            check_id="compose_generator_is_idempotent",
            name="Docker Compose generator output is up to date",
            passed=False,
            message="Docker Compose generator script is missing",
            details=[str(generator_script)],
        )

    run_result = run_command(
        [sys.executable, str(generator_script), "--check", str(ctx.repo_root)],
        cwd=ctx.repo_root,
    )
    if run_result.returncode != 0:
        details: list[str] = [f"exit code: {run_result.returncode}"]
        if run_result.stderr.strip():
            details.append(f"stderr: {run_result.stderr.strip()}")
        if run_result.stdout.strip():
            details.append(f"stdout: {run_result.stdout.strip()}")
        return CheckResult(
            check_id="compose_generator_is_idempotent",
            name="Docker Compose generator output is up to date",
            passed=False,
            message="Docker Compose file is not generated from the current launch metadata",
            details=details,
        )

    return CheckResult(
        check_id="compose_generator_is_idempotent",
        name="Docker Compose generator output is up to date",
        passed=True,
        message="Docker Compose file matches generator output",
        details=[],
    )


def check_helm_generator_is_idempotent(ctx: CheckContext) -> CheckResult:
    """Check that the committed Helm charts match generator output."""
    generator_script = ctx.repo_root / ".openads-dev-environment" / "scripts" / "generate_helm.py"
    if not generator_script.exists():
        return CheckResult(
            check_id="helm_generator_is_idempotent",
            name="Helm chart generator output is up to date",
            passed=False,
            message="Helm chart generator script is missing",
            details=[str(generator_script)],
        )

    run_result = run_command(
        [sys.executable, str(generator_script), "--check", str(ctx.repo_root)],
        cwd=ctx.repo_root,
    )
    if run_result.returncode != 0:
        details: list[str] = [f"exit code: {run_result.returncode}"]
        if run_result.stderr.strip():
            details.append(f"stderr: {run_result.stderr.strip()}")
        if run_result.stdout.strip():
            details.append(f"stdout: {run_result.stdout.strip()}")
        return CheckResult(
            check_id="helm_generator_is_idempotent",
            name="Helm chart generator output is up to date",
            passed=False,
            message="Helm charts are not generated from the current launch metadata",
            details=details,
        )

    return CheckResult(
        check_id="helm_generator_is_idempotent",
        name="Helm chart generator output is up to date",
        passed=True,
        message="Helm charts match generator output",
        details=[],
    )


def check_generated_readmes_have_no_todo(ctx: CheckContext) -> CheckResult:
    offenders: list[str] = []

    for readme_path in generated_readme_paths(ctx.repo_root):
        if not readme_path.exists():
            continue
        rel_path = readme_path.relative_to(ctx.repo_root).as_posix()
        todo_lines = find_todo_lines(readme_path)
        offenders.extend(f"{rel_path}:{line}" for line in todo_lines)

    if offenders:
        return CheckResult(
            check_id="generated_readmes_have_no_todo",
            name='Top-level and generated package READMEs contain no "TODO"',
            passed=False,
            message='Found "TODO" placeholders in top-level or generated package README files',
            details=sorted(offenders),
        )

    return CheckResult(
        check_id="generated_readmes_have_no_todo",
        name='Top-level and generated package READMEs contain no "TODO"',
        passed=True,
        message='Top-level and generated package README files contain no "TODO" placeholders',
        details=[],
    )


def check_docker_ros_ci_has_no_todo(ctx: CheckContext) -> CheckResult:
    candidate_paths = [
        ctx.repo_root / ".github" / "workflows" / "docker-ros.yml",
        ctx.repo_root / ".gitlab-ci.yml",
    ]

    present_paths = [path for path in candidate_paths if path.is_file()]
    if not present_paths:
        return CheckResult(
            check_id="docker_ros_ci_has_no_todo",
            name='docker-ros CI files contain no "TODO"',
            passed=True,
            message="No root docker-ros CI files found to validate",
            details=[],
        )

    offenders: list[str] = []
    for path in present_paths:
        rel_path = path.relative_to(ctx.repo_root).as_posix()
        todo_lines = find_todo_lines(path)
        offenders.extend(f"{rel_path}:{line}" for line in todo_lines)

    if offenders:
        return CheckResult(
            check_id="docker_ros_ci_has_no_todo",
            name='docker-ros CI files contain no "TODO"',
            passed=False,
            message='Found "TODO" placeholder text in root docker-ros CI files',
            details=sorted(offenders),
        )

    return CheckResult(
        check_id="docker_ros_ci_has_no_todo",
        name='docker-ros CI files contain no "TODO"',
        passed=True,
        message='Root docker-ros CI files contain no "TODO" placeholder text',
        details=[],
    )


CHECKS: dict[str, tuple[str, CheckFn]] = {
    "no_top_level_package_xml": ("No top-level package.xml", check_no_top_level_package_xml),
    "top_level_license": (
        'Top-level "LICENSE" file specifies a license',
        check_top_level_license,
    ),
    "source_files_have_copyright_notice": (
        "Tracked .cpp/.hpp/.py files include copyright and license notice",
        check_source_files_have_copyright_notice,
    ),
    "cpp_code_has_doxygen_docs": (
        "Tracked C++ functions are documented for Doxygen",
        check_cpp_code_has_doxygen_docs,
    ),
    "ros_nodes_have_parameter_loader": (
        "ROS nodes define parameter loader helper",
        check_ros_nodes_have_parameter_loader,
    ),
    "ros_cmake_has_required_lint_block": (
        "ROS CMake packages with targets include required lint block",
        check_ros_cmake_has_required_lint_block,
    ),
    "ros_packagexml_has_required_testdepends": (
        "ROS CMake packages with targets include required package.xml test_depend block",
        check_ros_packagexml_has_required_testdepends,
    ),
    "ros_packagexml_has_required_metadata": (
        "ROS packages include required package.xml metadata",
        check_ros_packagexml_has_required_metadata,
    ),
    "ros_pubsub_topics_private_namespace": (
        "ROS pub/sub topics use private namespace",
        check_ros_pubsub_topics_private_namespace,
    ),
    "default_launch_remappable_topics_cover_node_pubsub": (
        "Default launch remappable topics cover node pub/sub topics",
        check_default_launch_remappable_topics_cover_node_pubsub,
    ),
    "required_top_level_symlinks": (
        "Required top-level symlinks",
        check_required_top_level_symlinks,
    ),
    "required_root_ci_workflows": (
        "Required root CI workflow files",
        check_required_root_ci_workflows,
    ),
    "root_ci_workflows_match_templates": (
        "Root CI workflows include workflow_call template fields",
        check_root_ci_workflows_match_templates,
    ),
    "dev_environment_at_remote_main": (
        ".openads-dev-environment matches origin/main",
        check_dev_environment_at_remote_main,
    ),
    "readme_generator_is_idempotent": (
        "README generator produces no git changes",
        check_readme_generator_is_idempotent,
    ),
    "compose_generator_is_idempotent": (
        "Docker Compose generator output is up to date",
        check_compose_generator_is_idempotent,
    ),
    "helm_generator_is_idempotent": (
        "Helm chart generator output is up to date",
        check_helm_generator_is_idempotent,
    ),
    "generated_readmes_have_no_todo": (
        'Top-level and generated package READMEs contain no "TODO"',
        check_generated_readmes_have_no_todo,
    ),
    "docker_ros_ci_has_no_todo": (
        'docker-ros CI files contain no "TODO"',
        check_docker_ros_ci_has_no_todo,
    ),
}


def parse_csv_ids(raw: str | None) -> set[str]:
    if not raw:
        return set()
    return {part.strip() for part in raw.split(",") if part.strip()}


def resolve_repo_root(cli_repo_root: str | None) -> Path:
    if cli_repo_root:
        return Path(cli_repo_root).resolve()

    script_path = Path(__file__).resolve()
    # .../<repo>/.openads-dev-environment/scripts/check_repository_consistency.py
    return script_path.parents[2]


def resolve_selected_checks(only: set[str], skip: set[str]) -> tuple[list[str], str | None]:
    known = set(CHECKS.keys())

    unknown_only = sorted(only - known)
    unknown_skip = sorted(skip - known)
    if unknown_only or unknown_skip:
        parts = []
        if unknown_only:
            parts.append(f"Unknown --only check id(s): {', '.join(unknown_only)}")
        if unknown_skip:
            parts.append(f"Unknown --skip check id(s): {', '.join(unknown_skip)}")
        return [], "\n".join(parts)

    selected = list(CHECKS.keys())
    if only:
        selected = [check_id for check_id in selected if check_id in only]

    if skip:
        selected = [check_id for check_id in selected if check_id not in skip]

    return selected, None


def run_checks(ctx: CheckContext, selected_check_ids: list[str]) -> list[CheckResult]:
    results: list[CheckResult] = []
    for check_id in selected_check_ids:
        _, check_fn = CHECKS[check_id]
        results.append(check_fn(ctx))
    return results


def use_color(stream: object) -> bool:
    if os.getenv("NO_COLOR") is not None:
        return False
    isatty = getattr(stream, "isatty", None)
    return bool(callable(isatty) and isatty())


def colorize(text: str, color: str, enabled: bool) -> str:
    if not enabled:
        return text
    return f"{color}{text}{ANSI_RESET}"


def print_detail(detail: str) -> None:
    lines = detail.splitlines()
    if not lines:
        print("  -")
        return
    print(f"  - {lines[0]}")
    for line in lines[1:]:
        print(f"    {line}")


def print_report(ctx: CheckContext, results: list[CheckResult]) -> None:
    colors_enabled = use_color(sys.stdout)

    print(f"Repository consistency check: {ctx.repo_root}")
    print(f"Checks executed: {len(results)}")

    for result in results:
        status = "PASS" if result.passed else "FAIL"
        status_color = ANSI_GREEN if result.passed else ANSI_RED
        colored_status = colorize(status, status_color, colors_enabled)
        print(f"{colored_status:<14} {result.check_id:<36} {result.message}")

    failed = [result for result in results if not result.passed]
    if failed:
        print("\nFailure details:")
        for result in failed:
            colored_check_id = colorize(result.check_id, ANSI_RED, colors_enabled)
            print(f"- {colored_check_id}")
            if result.details:
                for detail in result.details:
                    print_detail(detail)
            else:
                print("  - (no details provided)")

    passed_count = len([result for result in results if result.passed])
    failed_count = len(results) - passed_count
    if failed_count > 0:
        result_prefix = colorize("Result", ANSI_RED, colors_enabled)
    else:
        result_prefix = colorize("Result", ANSI_GREEN, colors_enabled)
    summary = f"{result_prefix}: {passed_count} passed, {failed_count} failed, {len(results)} total"
    if len(results) == 0:
        summary = colorize(summary, ANSI_YELLOW, colors_enabled)
    print(f"\n{summary}")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run top-level repository consistency checks")
    parser.add_argument("--repo-root", help="Path to repository root (defaults to inferred top-level)")
    parser.add_argument("--only", help="Comma-separated check IDs to run")
    parser.add_argument("--skip", help="Comma-separated check IDs to skip")
    return parser


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()

    repo_root = resolve_repo_root(args.repo_root)
    if not repo_root.exists() or not repo_root.is_dir():
        print(f"ERROR: repository root does not exist or is not a directory: {repo_root}", file=sys.stderr)
        return 2

    only = parse_csv_ids(args.only)
    skip = parse_csv_ids(args.skip)
    selected_check_ids, error = resolve_selected_checks(only, skip)
    if error:
        print(f"ERROR: {error}", file=sys.stderr)
        print(f"Known check IDs: {', '.join(CHECKS.keys())}", file=sys.stderr)
        return 2

    ctx = CheckContext(repo_root=repo_root, selected_check_ids=tuple(selected_check_ids))
    results = run_checks(ctx, selected_check_ids)
    print_report(ctx, results)

    return 0 if all(result.passed for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
