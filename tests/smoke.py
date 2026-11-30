"""Run all six demo stages against real local Docker images."""
import json
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import urlopen
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aegis import demo
from aegis.engine import Lead, TERMINAL
from aegis.sandbox import Docker


class RepairSmokeLead(Lead):
    def ask_model(self, session, role, data, agent, until, sample, *, instruction=None):
        draft = super().ask_model(session, role, data, agent, until, sample, instruction=instruction)
        if role == "development" and "index.html" in draft["files"]:
            repair = data.get("repair")
            if not repair:
                draft["files"]["index.html"] = draft["files"]["index.html"].replace(demo.TITLE, "Wrong title for QA", 1)
            elif repair["round"] == 1:
                draft["files"]["index.html"] = draft["files"]["index.html"].replace('id="itinerary-title"', 'id="wrong-title"')
        return draft


def main():
    Docker().doctor()
    # Docker Desktop only shares configured host paths with its VM.
    with tempfile.TemporaryDirectory(prefix=".aegis-smoke-", dir=Path.cwd()) as scratch:
        lead = RepairSmokeLead(Path(scratch))
        try:
            project = lead.store.project("Real Docker smoke test", "")
            demo.EXAMPLES["lead"]["specialists"] = [
                {"name": "Acceptance specialist", "persona": "Focus on observable user outcomes.",
                 "assignment": "Review the board and suggest acceptance checks.", "stage": "architecture",
                 "criterion": "AC1", "paths": [], "deliverable": "One testable board state invariant."},
                {"name": "Accessibility specialist", "persona": "Focus on keyboard navigation.",
                 "assignment": "Identify missing accessibility scenarios.", "stage": "architecture",
                 "criterion": "AC2", "paths": [], "deliverable": "One keyboard interaction to preserve."},
            ]
            demo.EXAMPLES["lead"]["sandbox_sizes"] = {"build": "compact", "specialist": "compact"}
            demo.EXAMPLES["lead"]["crew_notes"] = {"development": "Keep a stable heading for the QA journey."}
            demo.EXAMPLES["architecture"]["implementation"] = {"interface": "Use the existing DOM IDs and load app.js from index.html.",
                "tasks": [
                    {"name": "Page structure", "assignment": "Build the entry page and runtime manifest.",
                     "paths": ["index.html", "harness.json"], "read_paths": [], "criteria": ["AC1"]},
                    {"name": "Board behavior", "assignment": "Implement board interactions and styling.",
                     "paths": ["app.js", "styles.css", "panorama.css"], "read_paths": ["index.html"], "criteria": ["AC2"]},
                ]}
            target_check = {"id": "AC5", "description": "Observe the board on a separate hosted deployment."}
            demo.EXAMPLES["lead"]["criteria"] = [
                *demo.EXAMPLES["lead"]["criteria"], {**target_check, "verification": "target"}]
            sid = lead.launch(project["id"], "", sample=True, verify_build=True)
            deadline = time.monotonic() + 600
            while time.monotonic() < deadline:
                session = lead.get(sid)
                if session["state"] in TERMINAL:
                    break
                time.sleep(0.35)
            if session["state"] != "completed":
                raise AssertionError(f"{session['stage']} ended with {session['state']}: {session['error']}")
            summary = lead.store.summary(sid)
            assert len(summary["gates"]) == 7
            developers = [agent for agent in summary["agents"] if agent["role"] == "development"]
            assert len(developers) == 5
            workers = [item for item in developers if item["profile"].get("persona_name")]
            assert len(workers) == 2 and all(item["profile"]["network"] == "none" for item in workers)
            assert lead.store.row("SELECT id FROM events WHERE session_id=? AND kind='implementation_integrated'", (sid,))
            repairs = lead.store.rows("SELECT payload FROM events WHERE session_id=? AND kind='repair_requested' ORDER BY id", (sid,))
            assert [item["payload"]["round"] for item in repairs] == [1, 2]
            specialists = [agent for agent in summary["agents"] if agent["role"] == "specialist"]
            assert len(specialists) == 2 and all(agent["status"] == "Success" for agent in specialists)
            assert all(agent["stage"] == "architecture" and agent["profile"]["network"] == "none" for agent in specialists)
            architecture = next(gate for gate in summary["gates"] if gate["stage"] == "architecture")
            assert [item["criterion"] for item in architecture["details"]["specialists"]] == ["AC1", "AC2"]
            testing = next(gate for gate in summary["gates"] if gate["stage"] == "qa")
            assert testing["details"]["repair_round"] == 2
            assert testing["details"]["evidence"]["runtime_scope"]["runner_executed_browser_journeys"]
            assert summary["plan"]["target_checks"] == [{**target_check, "status": "not_run"}]
            release = summary["gates"][-1]["details"]
            assert release["evidence"]["security_review"]["isolation"]["network"] == "none"
            assert release["reviews"][0]["review"]["security"]["checks"]
            assert lead.dream()["playbooks_revised"] == 9
            with urlopen(session["preview"], timeout=15) as response:
                assert demo.TITLE.encode() in response.read()
                assert response.headers["Cross-Origin-Opener-Policy"] == "same-origin"
            with urlopen(session["preview"] + "/panorama.css", timeout=15) as response:
                assert b"data:image/webp;base64," in response.read()
            with ZipFile(session["bundle"]) as archive:
                assert archive.testzip() is None and set(demo.FILES) <= set(archive.namelist())
                assert json.loads(archive.read(".omni-build.json"))["verification"] == {
                    "scope": "build", "target_checks": [{**target_check, "status": "not_run"}]}
            print("Lead plan, specialists, parallel implementation, QA repair, release security, isolated preview, and build ZIP passed.")
        finally:
            lead.close()


if __name__ == "__main__":
    main()
