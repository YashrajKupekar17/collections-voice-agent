"""Journeys already running must survive a new version of the workflow (Temporal replay testing).

The histories were recorded from earlier versions (tests/replay/record.py). Replaying them through the
current CaseWorkflow raises a non-determinism error if a change reorders steps without workflow.patched().
"""

import asyncio
from pathlib import Path

import pytest
from temporalio.client import WorkflowHistory
from temporalio.worker import Replayer

from journey.workflow import CaseWorkflow

HISTORIES = sorted(Path(__file__).parent.glob("*.json"))


@pytest.mark.parametrize("path", HISTORIES, ids=[p.stem for p in HISTORIES])
def test_recorded_journeys_replay_on_the_current_workflow(path):
    history = WorkflowHistory.from_json(path.stem, path.read_text())
    asyncio.run(Replayer(workflows=[CaseWorkflow]).replay_workflow(history))
