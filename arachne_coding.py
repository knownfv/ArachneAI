"""Coding and debugging tools for the Arachne desktop assistant.

This module is intentionally separate from Arachne's main assistant flow.  It
offers a bounded project workspace, project inspection, staged file edits,
command execution with approval gates, and reversible change records.
"""

from __future__ import annotations

import difflib
import fnmatch
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
import uuid


class CodingDebuggingService:
    """Project-scoped coding/debugging workflow with conservative safeguards."""

    MAX_FILE_BYTES = 800_000
    MAX_CONTEXT_BYTES = 160_000
    MAX_FILES_LISTED = 500
    MAX_SEARCH_RESULTS = 100
    MAX_COMMAND_SECONDS = 30
    MAX_AGENT_ITERATIONS = 3

    DEFAULT_IGNORES = {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "dist",
        "build",
        ".next",
        ".nuxt",
        "coverage",
        ".coverage",
        ".tox",
        ".idea",
        ".vscode",
    }

    TEXT_EXTENSIONS = {
        ".bat",
        ".c",
        ".cfg",
        ".cmd",
        ".cpp",
        ".cs",
        ".css",
        ".csv",
        ".go",
        ".h",
        ".hpp",
        ".html",
        ".ini",
        ".java",
        ".js",
        ".json",
        ".jsx",
        ".md",
        ".php",
        ".ps1",
        ".py",
        ".rb",
        ".rs",
        ".sh",
        ".sql",
        ".toml",
        ".ts",
        ".tsx",
        ".txt",
        ".xml",
        ".yaml",
        ".yml",
    }

    CONFIG_FILES = {
        "package.json",
        "pyproject.toml",
        "requirements.txt",
        "setup.py",
        "setup.cfg",
        "tox.ini",
        "pytest.ini",
        "tsconfig.json",
        "vite.config.js",
        "vite.config.ts",
        "webpack.config.js",
        "Cargo.toml",
        "go.mod",
        "pom.xml",
        "build.gradle",
        "Makefile",
        "README.md",
    }

    SECRET_NAMES = {
        ".env",
        ".env.local",
        ".env.development",
        ".env.production",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "credentials.json",
        "secrets.json",
    }

    SECRET_PATTERNS = (
        re.compile(r"(?i)(api[_-]?key|token|secret|password|passwd|private[_-]?key)\s*[:=]\s*([^\s,;]+)"),
        re.compile(r"(?i)(authorization:\s*bearer\s+)([a-z0-9._\-]+)"),
        re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),
    )

    DANGEROUS_COMMAND_WORDS = {
        "rm",
        "del",
        "erase",
        "rmdir",
        "remove-item",
        "format",
        "shutdown",
        "restart-computer",
        "git",
        "pip",
        "npm",
        "pnpm",
        "yarn",
        "cargo",
        "poetry",
    }

    SAFE_COMMAND_PREFIXES = (
        ("python", "-m", "py_compile"),
        ("python3", "-m", "py_compile"),
        ("py", "-m", "py_compile"),
        ("python", "-m", "pytest"),
        ("python3", "-m", "pytest"),
        ("python", "-m", "unittest"),
        ("python3", "-m", "unittest"),
        ("py", "-m", "pytest"),
        ("py", "-m", "unittest"),
        ("pytest",),
        ("node", "--check"),
        ("npm", "test"),
        ("npm", "run", "test"),
        ("npm", "run", "build"),
    )

    PYTHON_COMMANDS = {"python", "python3", "py"}

    def __init__(self, audit_callback=None):
        self.workspace = Path(__file__).resolve().parent
        self.audit_callback = audit_callback
        self.pending_changes = {}
        self.change_history = []
        self._ignore_patterns = self._load_ignore_patterns(self.workspace)

    def status(self):
        return {
            "success": True,
            "workspace": str(self.workspace) if self.workspace else "",
            "pending_changes": len(self.pending_changes),
            "changes": list(self.change_history[-25:]),
            "message": "Coding & Debugging is ready." if self.workspace else "Select a project workspace to begin.",
        }

    def select_workspace(self, path_value):
        path = self._resolve_workspace(path_value)
        if path is None:
            return self._result(False, "select_workspace", "Choose an existing project folder.")
        self.workspace = path
        self._ignore_patterns = self._load_ignore_patterns(path)
        self._audit("coding_workspace_selected", {"workspace": str(path)})
        return self._result(True, "select_workspace", f"Workspace selected: {path}", workspace=str(path))

    def inspect_project(self, workspace=None):
        if workspace:
            selected = self.select_workspace(workspace)
            if not selected["success"]:
                return selected
        root = self._require_workspace()
        if isinstance(root, dict):
            return root

        files = []
        source_counts = {}
        configs = []
        tests = []
        total_bytes = 0
        skipped = 0
        for path in self._iter_project_files(root):
            if len(files) >= self.MAX_FILES_LISTED:
                skipped += 1
                continue
            rel = self._relative(path)
            size = self._file_size(path)
            total_bytes += size
            item = {
                "path": rel,
                "size": size,
                "kind": self._classify_file(path),
            }
            files.append(item)
            suffix = path.suffix.lower() or "<none>"
            if item["kind"] == "source":
                source_counts[suffix] = source_counts.get(suffix, 0) + 1
            if path.name in self.CONFIG_FILES:
                configs.append(rel)
            if self._looks_like_test(path):
                tests.append(rel)

        summary = self._project_summary(root, files, configs, tests, source_counts)
        return self._result(
            True,
            "inspect_project",
            "Project inspection complete.",
            workspace=str(root),
            summary=summary,
            files=files,
            configs=configs,
            tests=tests[:100],
            source_counts=source_counts,
            total_bytes=total_bytes,
            skipped=skipped,
        )

    def read_file(self, path_value):
        path = self._resolve_in_workspace(path_value)
        if path is None or not path.is_file():
            return self._result(False, "read_file", "File not found inside the selected workspace.")
        if self._is_secret_path(path):
            return self._result(False, "read_file", "That file looks secret-sensitive, so it was not opened.")
        if self._file_size(path) > self.MAX_FILE_BYTES:
            return self._result(False, "read_file", "That file is too large for the coding panel.")
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as error:
            return self._result(False, "read_file", f"Could not read the file: {error}")
        return self._result(
            True,
            "read_file",
            f"Read {self._relative(path)}.",
            path=self._relative(path),
            content=self._redact_secrets(text),
        )

    def search_project(self, query):
        root = self._require_workspace()
        if isinstance(root, dict):
            return root
        needle = str(query or "").strip()
        if not needle:
            return self._result(False, "search_project", "Provide text to search for.")
        results = []
        lowered = needle.casefold()
        for path in self._iter_project_files(root):
            if len(results) >= self.MAX_SEARCH_RESULTS:
                break
            if self._is_secret_path(path) or self._classify_file(path) == "binary":
                continue
            if self._file_size(path) > self.MAX_FILE_BYTES:
                continue
            try:
                for line_number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
                    if lowered in line.casefold():
                        results.append({
                            "path": self._relative(path),
                            "line": line_number,
                            "text": self._redact_secrets(line.strip())[:300],
                        })
                        if len(results) >= self.MAX_SEARCH_RESULTS:
                            break
            except OSError:
                continue
        return self._result(True, "search_project", f"Found {len(results)} matches.", results=results)

    def run_task(self, task, options=None):
        root = self._require_workspace()
        if isinstance(root, dict):
            return root
        options = options if isinstance(options, dict) else {}
        task_text = str(task or "").strip()
        if not task_text:
            return self._result(False, "run_task", "Describe the coding task first.")

        events = []
        events.append(self._event("understand", "Task received.", detail=task_text[:500]))

        inspection = self.inspect_project()
        if not inspection.get("success"):
            return inspection
        events.append(self._event("inspect", "Project structure inspected.", detail=inspection["summary"]))

        plan = self._plan_for_task(task_text, inspection)
        events.append(self._event("plan", "Implementation plan prepared.", detail="\n".join(plan)))

        changes = self._changes_from_options(options)
        if not changes:
            parsed = self._parse_natural_change(task_text)
            if parsed:
                changes = [parsed]

        pending = None
        if changes:
            preview = self.preview_changes(changes, reason=task_text)
            events.append(self._event("edit", preview["message"], detail=preview.get("summary", "")))
            if preview.get("success"):
                pending = preview
        else:
            events.append(self._event("edit", "No file edits were inferred. Use an explicit file path/content request or the review controls."))

        command_result = None
        command = options.get("command") or self._suggest_check_command(inspection, changes)
        if command:
            command_result = self.run_command(command, approved=bool(options.get("approved")), timeout_seconds=options.get("timeout_seconds"))
            events.append(self._event("check", command_result.get("message", "Command finished."), detail=self._command_excerpt(command_result)))
        else:
            events.append(self._event("check", "No safe automatic check was identified."))

        summary = self._summarize_task(task_text, pending, command_result)
        events.append(self._event("summarize", "Task loop complete.", detail=summary))
        return self._result(
            True,
            "run_task",
            summary,
            events=events[-(self.MAX_AGENT_ITERATIONS * 3 + 4):],
            plan=plan,
            pending_change=pending,
            command_result=command_result,
            inspection_summary=inspection["summary"],
        )

    def preview_changes(self, changes, reason=""):
        root = self._require_workspace()
        if isinstance(root, dict):
            return root
        clean_changes = []
        diffs = []
        for change in changes if isinstance(changes, list) else []:
            if not isinstance(change, dict):
                continue
            rel = str(change.get("path") or "").strip()
            path = self._resolve_in_workspace(rel, allow_missing=True)
            if path is None:
                return self._result(False, "preview_changes", f"Rejected path outside workspace: {rel}")
            if self._is_secret_path(path):
                return self._result(False, "preview_changes", f"Refusing to modify secret-sensitive file: {rel}")
            if path.exists() and path.is_dir():
                return self._result(False, "preview_changes", f"Cannot replace a directory: {rel}")

            old = ""
            existed = path.exists()
            if existed:
                if self._file_size(path) > self.MAX_FILE_BYTES:
                    return self._result(False, "preview_changes", f"File is too large to edit safely: {rel}")
                old = path.read_text(encoding="utf-8", errors="replace")

            if "content" in change:
                new = str(change.get("content") or "")
            elif "find" in change and "replace" in change:
                find = str(change.get("find") or "")
                if not find:
                    return self._result(False, "preview_changes", "Find text cannot be blank.")
                if find not in old:
                    return self._result(False, "preview_changes", f"Find text was not found in {rel}.")
                new = old.replace(find, str(change.get("replace") or ""), 1)
            else:
                return self._result(False, "preview_changes", "Each change needs content or find/replace fields.")

            rel_path = self._relative(path)
            clean_changes.append({
                "path": rel_path,
                "absolute_path": str(path),
                "old": old,
                "new": new,
                "existed": existed,
            })
            diffs.append({
                "path": rel_path,
                "diff": self._make_diff(rel_path, old, new),
            })

        if not clean_changes:
            return self._result(False, "preview_changes", "No valid file changes were provided.")

        token = uuid.uuid4().hex
        self.pending_changes[token] = {
            "token": token,
            "created_at": time.time(),
            "reason": str(reason or "")[:1000],
            "changes": clean_changes,
            "diffs": diffs,
        }
        return self._result(
            True,
            "preview_changes",
            f"{len(clean_changes)} file change(s) staged for review.",
            token=token,
            summary=self._change_summary(clean_changes),
            diffs=diffs,
        )

    def apply_change(self, token):
        pending = self.pending_changes.pop(str(token or ""), None)
        if not pending:
            return self._result(False, "apply_change", "No pending change matched that review token.")
        applied = []
        try:
            for change in pending["changes"]:
                path = Path(change["absolute_path"])
                current = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
                if current != change["old"]:
                    raise RuntimeError(f"{change['path']} changed after the preview was created.")

            for change in pending["changes"]:
                path = Path(change["absolute_path"])
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(change["new"], encoding="utf-8")
                applied.append(change)
        except Exception as error:
            self.pending_changes[pending["token"]] = pending
            return self._result(False, "apply_change", f"Could not apply the change safely: {error}")

        change_id = uuid.uuid4().hex[:12]
        record = {
            "id": change_id,
            "applied_at": time.time(),
            "reason": pending.get("reason", ""),
            "files": [item["path"] for item in applied],
            "changes": applied,
        }
        self.change_history.append(record)
        self._audit("coding_change_applied", {"id": change_id, "files": record["files"]})
        return self._result(True, "apply_change", f"Applied {len(applied)} file change(s).", change_id=change_id, files=record["files"])

    def reject_change(self, token):
        removed = self.pending_changes.pop(str(token or ""), None)
        if not removed:
            return self._result(False, "reject_change", "No pending change matched that review token.")
        return self._result(True, "reject_change", "Pending change rejected.", token=str(token))

    def revert_change(self, change_id):
        record = next((item for item in reversed(self.change_history) if item.get("id") == change_id), None)
        if not record:
            return self._result(False, "revert_change", "No applied change matched that id.")
        try:
            for change in reversed(record["changes"]):
                path = Path(change["absolute_path"])
                current = path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
                if current != change["new"]:
                    return self._result(
                        False,
                        "revert_change",
                        f"Refusing to revert {change['path']} because it changed after ARACHNE applied it.",
                    )
                if change["existed"]:
                    path.write_text(change["old"], encoding="utf-8")
                elif path.exists():
                    path.unlink()
        except Exception as error:
            return self._result(False, "revert_change", f"Could not revert the change: {error}")
        self._audit("coding_change_reverted", {"id": change_id, "files": record["files"]})
        return self._result(True, "revert_change", f"Reverted change {change_id}.", files=record["files"])

    def run_command(self, command, approved=False, timeout_seconds=None):
        root = self._require_workspace()
        if isinstance(root, dict):
            return root
        command_text = str(command or "").strip()
        if not command_text:
            return self._result(False, "run_command", "Provide a command to run.")
        validation = self._validate_command(command_text, approved=approved)
        if not validation["allowed"]:
            return self._result(
                False,
                "run_command",
                validation["message"],
                requires_approval=validation.get("requires_approval", False),
                command=command_text,
            )

        timeout = self._bounded_timeout(timeout_seconds)
        started = time.time()
        try:
            completed = subprocess.run(
                validation["argv"],
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            status = "passed" if completed.returncode == 0 else "failed"
            return self._result(
                completed.returncode == 0,
                "run_command",
                f"Command {status}: {command_text}",
                command=command_text,
                returncode=completed.returncode,
                stdout=self._redact_secrets((completed.stdout or "")[-12000:]),
                stderr=self._redact_secrets((completed.stderr or "")[-12000:]),
                duration_seconds=round(time.time() - started, 2),
            )
        except subprocess.TimeoutExpired as error:
            return self._result(
                False,
                "run_command",
                f"Command timed out after {timeout} seconds.",
                command=command_text,
                stdout=self._redact_secrets((error.stdout or "")[-6000:] if isinstance(error.stdout, str) else ""),
                stderr=self._redact_secrets((error.stderr or "")[-6000:] if isinstance(error.stderr, str) else ""),
                timed_out=True,
            )
        except OSError as error:
            return self._result(False, "run_command", f"Could not start command: {error}", command=command_text)

    def _resolve_workspace(self, path_value):
        text = str(path_value or "").strip().strip('"')
        if not text:
            return None
        try:
            path = Path(text).expanduser().resolve()
        except Exception:
            return None
        if not path.exists() or not path.is_dir():
            return None
        return path

    def _require_workspace(self):
        if self.workspace is None:
            return self._result(False, "workspace_required", "Select a project workspace first.")
        return self.workspace

    def _resolve_in_workspace(self, path_value, allow_missing=False):
        root = self._require_workspace()
        if isinstance(root, dict):
            return None
        text = str(path_value or "").strip().strip('"')
        if not text:
            return None
        path = Path(text).expanduser()
        if not path.is_absolute():
            path = root / path
        try:
            path = path.resolve()
            path.relative_to(root)
        except Exception:
            return None
        if not allow_missing and not path.exists():
            return None
        return path

    def _iter_project_files(self, root):
        for directory, names, filenames in os.walk(root):
            directory_path = Path(directory)
            names[:] = [
                name for name in names
                if not self._is_ignored(directory_path / name, is_dir=True)
            ]
            for filename in sorted(filenames):
                path = directory_path / filename
                if self._is_ignored(path, is_dir=False) or self._is_secret_path(path):
                    continue
                yield path

    def _load_ignore_patterns(self, root):
        patterns = []
        gitignore = root / ".gitignore"
        if gitignore.is_file() and self._file_size(gitignore) < 200_000:
            try:
                for line in gitignore.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if line and not line.startswith("#") and not line.startswith("!"):
                        patterns.append(line)
            except OSError:
                pass
        return patterns

    def _is_ignored(self, path, is_dir=False):
        name = path.name
        if name in self.DEFAULT_IGNORES:
            return True
        rel = self._relative(path)
        for pattern in self._ignore_patterns:
            clean = pattern.strip("/")
            if not clean:
                continue
            if pattern.endswith("/") and not is_dir:
                continue
            if fnmatch.fnmatch(name, clean) or fnmatch.fnmatch(rel, clean) or fnmatch.fnmatch(rel, clean + "/*"):
                return True
        return False

    def _is_secret_path(self, path):
        name = path.name.lower()
        rel = self._relative(path).lower()
        if name in self.SECRET_NAMES:
            return True
        return any(part in {"secrets", ".ssh"} for part in rel.split("/"))

    def _classify_file(self, path):
        if self._is_secret_path(path):
            return "secret"
        if path.name in self.CONFIG_FILES:
            return "config"
        if path.suffix.lower() in self.TEXT_EXTENSIONS:
            return "source" if path.suffix.lower() not in {".md", ".txt", ".csv"} else "text"
        return "binary"

    def _looks_like_test(self, path):
        rel = self._relative(path).lower()
        name = path.name.lower()
        return "/test" in rel or name.startswith("test_") or name.endswith(".test.js") or name.endswith(".spec.js")

    def _project_summary(self, root, files, configs, tests, source_counts):
        lines = [
            f"Workspace: {root}",
            f"Files indexed: {len(files)}",
            f"Configs: {', '.join(configs[:8]) if configs else 'none detected'}",
            f"Tests: {len(tests)} detected",
        ]
        if source_counts:
            counts = ", ".join(f"{key}: {value}" for key, value in sorted(source_counts.items()))
            lines.append(f"Languages/extensions: {counts}")
        return "\n".join(lines)

    def _plan_for_task(self, task, inspection):
        lowered = task.casefold()
        plan = [
            "Keep the work inside the selected workspace.",
            "Use indexed project files and configuration before changing code.",
            "Stage file edits as reviewable diffs before applying them.",
        ]
        if any(word in lowered for word in ("test", "fail", "bug", "debug", "error")):
            plan.append("Run the narrowest safe check command available and inspect real output.")
        if any(word in lowered for word in ("create", "modify", "edit", "replace", "refactor")):
            plan.append("Prepare targeted file changes and leave unrelated files untouched.")
        if not inspection.get("tests"):
            plan.append("Report that no dedicated test files were detected if verification is limited.")
        return plan

    def _changes_from_options(self, options):
        changes = options.get("changes") if isinstance(options, dict) else None
        return changes if isinstance(changes, list) else []

    def _parse_natural_change(self, task):
        text = str(task or "").strip()
        create_match = re.search(
            r"(?is)\bcreate\s+(?:a\s+)?(?:new\s+)?file\s+([A-Za-z0-9_./\\ -]+\.[A-Za-z0-9]+)\s+(?:with|containing|that contains)\s+(?:content\s*)?:?\s*(.+)$",
            text,
        )
        if create_match:
            content = self._strip_outer_code_fence(create_match.group(2).strip())
            return {"path": create_match.group(1).strip(), "content": content}
        replace_match = re.search(
            r"(?is)\breplace\s+in\s+file\s+([A-Za-z0-9_./\\ -]+\.[A-Za-z0-9]+)\s*:\s*(.+?)\s*(?:=>|with)\s*(.+)$",
            text,
        )
        if replace_match:
            return {
                "path": replace_match.group(1).strip(),
                "find": self._strip_quotes(replace_match.group(2).strip()),
                "replace": self._strip_quotes(replace_match.group(3).strip()),
            }
        return None

    def _strip_outer_code_fence(self, text):
        return re.sub(r"(?is)^```[a-z0-9_-]*\s*(.*?)\s*```$", r"\1", text).strip()

    def _strip_quotes(self, text):
        if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
            return text[1:-1]
        return text

    def _suggest_check_command(self, inspection, changes):
        change_paths = [str(item.get("path", "")) for item in changes or [] if isinstance(item, dict)]
        if change_paths and all(path.endswith(".py") for path in change_paths):
            return "python -m py_compile " + " ".join(shlex.quote(path) for path in change_paths)
        configs = set(inspection.get("configs", []))
        if "package.json" in configs:
            return "npm test"
        if any(name in configs for name in ("pytest.ini", "pyproject.toml", "setup.cfg")) or inspection.get("tests"):
            return "python -m unittest discover"
        return ""

    def _validate_command(self, command, approved=False):
        if re.search(r"[;&|><`]", command):
            return {"allowed": False, "message": "Shell control operators are not allowed in coding commands.", "requires_approval": True}
        try:
            argv = [
                self._strip_command_quotes(part)
                for part in shlex.split(command, posix=False)
            ]
        except ValueError as error:
            return {"allowed": False, "message": f"Could not parse command: {error}"}
        if not argv:
            return {"allowed": False, "message": "Command is empty."}
        lowered = tuple(part.lower() for part in argv)
        executable = lowered[0]
        is_safe = any(lowered[:len(prefix)] == prefix for prefix in self.SAFE_COMMAND_PREFIXES)
        if is_safe:
            argv = self._normalize_command_argv(argv)
            return {"allowed": True, "argv": argv}
        if executable in self.DANGEROUS_COMMAND_WORDS or any(word in lowered for word in ("install", "uninstall", "add", "remove", "delete")):
            if not approved:
                return {"allowed": False, "message": "This command needs explicit approval before it can run.", "requires_approval": True}
            argv = self._normalize_command_argv(argv)
            return {"allowed": True, "argv": argv}
        if not approved:
            return {"allowed": False, "message": "Unrecognized commands require approval before execution.", "requires_approval": True}
        argv = self._normalize_command_argv(argv)
        return {"allowed": True, "argv": argv}

    def _normalize_command_argv(self, argv):
        if argv and argv[0].casefold() in self.PYTHON_COMMANDS and sys.executable:
            return [sys.executable, *argv[1:]]
        return argv

    def _strip_command_quotes(self, value):
        text = str(value or "")
        if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
            return text[1:-1]
        return text

    def _bounded_timeout(self, timeout_seconds):
        try:
            timeout = int(timeout_seconds)
        except (TypeError, ValueError):
            timeout = self.MAX_COMMAND_SECONDS
        return max(1, min(120, timeout))

    def _make_diff(self, rel_path, old, new):
        return "\n".join(difflib.unified_diff(
            old.splitlines(),
            new.splitlines(),
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            lineterm="",
        ))

    def _change_summary(self, changes):
        parts = []
        for change in changes:
            action = "modify" if change["existed"] else "create"
            parts.append(f"{action}: {change['path']}")
        return "\n".join(parts)

    def _summarize_task(self, task, pending, command_result):
        lines = ["Coding workflow complete."]
        if pending:
            lines.append("A file change is staged for review; apply or reject it from the Coding panel.")
        else:
            lines.append("No file change was applied.")
        if command_result:
            lines.append(command_result.get("message", "Command finished."))
        return " ".join(lines)

    def _command_excerpt(self, result):
        if not result:
            return ""
        text = "\n".join(filter(None, [result.get("stdout", ""), result.get("stderr", "")]))
        return text[-2000:]

    def _redact_secrets(self, text):
        value = str(text or "")
        for pattern in self.SECRET_PATTERNS:
            def repl(match):
                if match.lastindex and match.lastindex >= 2:
                    return match.group(1) + "[REDACTED]"
                return "[REDACTED]"
            value = pattern.sub(repl, value)
        return value

    def _file_size(self, path):
        try:
            return path.stat().st_size
        except OSError:
            return 0

    def _relative(self, path):
        if self.workspace is None:
            return str(path).replace("\\", "/")
        try:
            return str(Path(path).resolve().relative_to(self.workspace)).replace("\\", "/")
        except Exception:
            return str(path).replace("\\", "/")

    def _event(self, stage, message, detail=""):
        return {
            "time": time.time(),
            "stage": stage,
            "message": str(message or ""),
            "detail": self._redact_secrets(str(detail or ""))[:4000],
        }

    def _audit(self, event_type, payload):
        if not self.audit_callback:
            return
        try:
            self.audit_callback(event_type, payload, success=True)
        except TypeError:
            self.audit_callback(event_type, payload)
        except Exception:
            pass

    def _result(self, success, action, message, **data):
        result = {
            "success": bool(success),
            "action": str(action or ""),
            "message": self._redact_secrets(str(message or "")),
        }
        safe_data = json.loads(json.dumps(data, default=str))
        result.update(safe_data)
        return result
