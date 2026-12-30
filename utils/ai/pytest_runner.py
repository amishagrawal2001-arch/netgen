"""
Pytest Runner for executing pytest scripts
"""

import os
import logging
import tempfile
from typing import Dict, List, Optional, Any
from pathlib import Path
from datetime import datetime

from utils.ai.pytest_device_runner import run_pytest

logger = logging.getLogger(__name__)


class PytestRunner:
    """Run pytest scripts and collect results"""

    # v0.5.245-followup (audit AI-*): default install path + user-writable fallback
    _DEFAULT_SCRIPTS_DIR = Path("/opt/OSTG/pytest_scripts")

    def __init__(self):
        # v0.5.245-followup (audit AI-*): pick a writable scripts_dir but do NOT
        # create it on import — create lazily on first write so non-root installs
        # (and list/get/delete callers that don't need the dir) don't blow up.
        env_dir = os.environ.get("NETGEN_DATA_DIR")
        if env_dir:
            self.scripts_dir = Path(env_dir).expanduser() / "pytest_scripts"
        else:
            self.scripts_dir = self._DEFAULT_SCRIPTS_DIR
        self._scripts_dir_ready = False

    def _ensure_scripts_dir(self) -> Path:
        """Create the scripts directory on first write, falling back to ~ on PermissionError."""
        # v0.5.245-followup (audit AI-*): lazy mkdir with fallback
        if self._scripts_dir_ready:
            return self.scripts_dir
        try:
            self.scripts_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            fallback = Path.home() / ".netgen" / "pytest_scripts"
            logger.warning(
                "Cannot create pytest scripts dir %s (%s); falling back to %s",
                self.scripts_dir, e, fallback,
            )
            fallback.mkdir(parents=True, exist_ok=True)
            self.scripts_dir = fallback
        self._scripts_dir_ready = True
        return self.scripts_dir
    
    def run_pytest_script(self, script_content: str, script_name: Optional[str] = None,
                          additional_args: Optional[List[str]] = None, env: Optional[Dict[str, str]] = None
                          ) -> Dict[str, Any]:
        """Save a script and run it. The names of the answer are those that
        programs know since the first version."""
        path = self._ensure_scripts_dir() / (script_name or f"test_{int(datetime.now().timestamp())}.py")
        path.write_text(script_content, encoding="utf-8")
        return {"script_name": path.name, **self._run(path, additional_args, env)}

    def run_pytest_file(self, file_path: str, additional_args: Optional[List[str]] = None,
                        env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        path = Path(file_path)
        if not path.exists():
            return {"success": False, "error": f"Script file not found: {file_path}"}
        return self._run(path, additional_args, env)

    @staticmethod
    def _run(path: Path, more: Optional[List[str]], env: Optional[Dict[str, str]]) -> Dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="netgen-pytest-") as folder:
            done = run_pytest(folder, str(path), more=[str(m) for m in more or ()], env=env)
        count = done["summary"]
        return {"success": bool(done["tests"]) and done["returncode"] == 0, "script_path": str(path),
                "returncode": done["returncode"], "stdout": done["output"], "stderr": done["error"],
                "tests_passed": count["passed"], "tests_failed": count["failed"] + count["error"],
                "tests_skipped": count["skipped"], "tests_total": count["total_tests"], "tests": done["tests"],
                "duration": round(sum(t["seconds"] for t in done["tests"]), 3),
                **({"error": done["error"]} if done["error"] else {})}

    def list_scripts(self) -> List[Dict[str, Any]]:
        """List all pytest scripts"""
        scripts = []

        # v0.5.245-followup (audit AI-*): tolerate missing dir (nothing written yet)
        if not self.scripts_dir.exists():
            return scripts

        for script_file in self.scripts_dir.glob("*.py"):
            try:
                stat = script_file.stat()
                scripts.append({
                    "name": script_file.name,
                    "path": str(script_file),
                    "size": stat.st_size,
                    "modified": datetime.fromtimestamp(stat.st_mtime).isoformat()
                })
            except Exception as e:
                logger.warning(f"Failed to get info for {script_file}: {e}")
        
        return scripts
    
    def get_script_content(self, script_name: str) -> Optional[str]:
        """Get content of a pytest script"""
        script_path = self.scripts_dir / script_name
        
        if not script_path.exists():
            return None
        
        try:
            with open(script_path, 'r') as f:
                return f.read()
        except Exception as e:
            logger.error(f"Failed to read script {script_name}: {e}")
            return None
    
    def delete_script(self, script_name: str) -> bool:
        """Delete a pytest script"""
        script_path = self.scripts_dir / script_name
        
        if not script_path.exists():
            return False
        
        try:
            script_path.unlink()
            logger.info(f"Deleted pytest script: {script_name}")
            return True
        except Exception as e:
            logger.error(f"Failed to delete script {script_name}: {e}")
            return False
