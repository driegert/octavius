"""Reopening a conversation's pi session after its process is gone (pi_sessions.py, pi_brain)."""

import json
import os
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pi_brain  # noqa: E402
from history import HistoryRecorder, init_db  # noqa: E402
from pi_sessions import PiSessionStore  # noqa: E402
import test_pi_brain  # noqa: E402


class ReopenTests(test_pi_brain.PiBrainTests):
    """Uses PiBrainTests' fixture against a real history database, not its tests."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        db = Path(self.tmp.name) / "h.db"
        init_db(db).close()
        self.recorder = HistoryRecorder(db)
        self.store = PiSessionStore(self.recorder.connect)
        self.manager.sessions = self.store
        self.history = self.recorder.start_conversation(source="voice", model="m")
        self.session = test_pi_brain._Session(self.manager)
        self.session.state.history_session = self.history
        self.fail_file = os.path.join(self.tmp.name, "fail.json")
        patch = mock.patch.dict(os.environ, {"FAKE_PI_FAIL_FILE": self.fail_file})
        patch.start()
        self.addCleanup(patch.stop)

    async def say(self, text):
        """A turn as run_turn drives it: record, stream, record, save."""
        self.history.add_message(role="user", content=text)
        out, statuses = await self.turn(self.session, text)
        self.history.add_message(role="assistant", content="".join(out))
        await self.manager.save_session(self.history.conv_id)
        return "".join(out), statuses

    async def restart(self):
        await self.manager.shutdown()
        self.manager = pi_brain.PiProcessManager(self.cfg, sessions=self.store)
        self.session.ws.app.state.pi_brain = self.manager

    def prompts(self):
        return [c["message"] for c in self.commands() if c["type"] == "prompt"]

    async def test_reopened_after_a_restart_without_a_transcript(self):
        await self.say("first")
        await self.restart()
        out, statuses = await self.say("second")
        self.assertEqual(out, "Hello there. How are you?")
        self.assertEqual(statuses, [pi_brain.RESUMING_STATUS])
        self.assertEqual(self.manager.resumes, 1)
        self.assertNotIn("Dave: first", self.prompts()[-1])
        self.assertNotIn("restored from history", self.prompts()[-1])
        _, statuses = await self.say("third")
        self.assertEqual(statuses, [])

    async def test_messages_recorded_outside_pi_are_replayed(self):
        await self.say("first")
        self.history.add_message(role="user", content="[image] what is this?")
        self.history.add_message(role="assistant", content="A heron.")
        await self.restart()
        await self.say("second")
        prompt = self.prompts()[-1]
        self.assertIn("Also said in this conversation", prompt)
        self.assertIn("Octavius: A heron.", prompt)
        self.assertNotIn("Dave: first", prompt)
        self.assertNotIn("Dave: second", prompt)

    async def test_replayed_private_reads_taint_the_reopened_session(self):
        await self.say("first")
        msg = self.history.add_message(role="tool", content="x")
        self.history.add_tool_call(message_id=msg, tool_name="email_get", server_name="evangeline-email",
                                   arguments={}, status="success")
        self.history.add_message(role="assistant", content="Mail says hi.")
        await self.restart()
        await self.say("second")
        self.assertIn(pi_brain.TAINT_MARKER, self.prompts()[-1])

    async def test_missing_file_starts_fresh_from_the_transcript(self):
        await self.say("first")
        os.remove(self.store.load(self.history.conv_id).session_file)
        await self.restart()
        await self.say("second")
        self.assertEqual((self.manager.resumes, self.manager.resume_failures), (0, 0))
        self.assertIn("Dave: first", self.prompts()[-1])

    async def test_a_file_pi_cannot_read_starts_fresh(self):
        await self.say("first")
        Path(self.store.load(self.history.conv_id).session_file).write_text("")
        await self.restart()
        await self.say("second")
        self.assertEqual((self.manager.resumes, self.manager.resume_failures), (0, 1))
        self.assertIn("Dave: first", self.prompts()[-1])

    async def test_a_session_that_kills_pi_is_not_tried_twice(self):
        await self.say("first")
        await self.restart()
        Path(self.fail_file).write_text(json.dumps({"_session_dies": True}))
        with self.assertRaises(pi_brain.PiTurnError):
            await self.say("second")
        self.assertIsNone(self.store.load(self.history.conv_id))
        out, _ = await self.say("third")
        self.assertEqual(out, "Hello there. How are you?")
        self.assertIn("restored from history", self.prompts()[-1])

    async def test_every_model_down_keeps_the_session(self):
        await self.say("first")
        await self.restart()
        Path(self.fail_file).write_text(json.dumps({h: "error:502 Bad Gateway" for h in self.manager.failover.hops}))
        with self.assertRaises(pi_brain.PiTurnError):
            await self.say("second")
        self.assertIsNotNone(self.store.load(self.history.conv_id))

    async def test_a_menu_thinking_level_does_not_become_the_default(self):
        self.manager.prefer(self.history.conv_id, "fake/model", "off")
        await self.say("first")
        await self.restart()
        await self.say("second")  # no menu choice: back to the starting level
        levels = [c["level"] for c in self.commands() if c["type"] == "set_thinking_level"]
        self.assertEqual(levels, ["off", "medium"])


# The fixture's own tests run in test_pi_brain.
for _name in [n for n in dir(test_pi_brain.PiBrainTests) if n.startswith("test_")]:
    setattr(ReopenTests, _name, None)
del _name
