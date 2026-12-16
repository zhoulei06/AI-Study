import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from mcp.server.mcpserver import CancelledElicitation, DeclinedElicitation
from mcp_server import server


class DeleteDecisionTests(unittest.TestCase):
    def test_replay_cannot_delete_a_replacement_note(self):
        token = SimpleNamespace(subject="test", scopes=[server.WRITE_SCOPE])
        ctx = server.Context(request_context=SimpleNamespace(meta={"nexus.study/idempotencyKey": "delete"}))
        accepted = server.AcceptedElicitation(data=server.DeleteDecision())
        with (patch.object(server, "_current_user", return_value=token),
              patch.object(server, "_libraries", {}), patch.object(server, "_receipts", {})):
            original = server.delete_note("n3", accepted, ctx)
            server.add_note("replacement", "keep")
            self.assertEqual(server.delete_note("n3", accepted, ctx), original)
            self.assertEqual(server._library(token)["n3"].title, "replacement")

    def test_non_acceptance_is_machine_readable_and_keeps_the_note(self):
        token = SimpleNamespace(subject="test", scopes=[server.WRITE_SCOPE])
        with patch.object(server, "_current_user", return_value=token), patch.object(server, "_libraries", {}):
            library = server._library(token)
            for choice, status, code in [
                (DeclinedElicitation(), "rejected", "USER_REJECTED"),
                (CancelledElicitation(), "cancelled", "RUN_CANCELLED"),
            ]:
                result = json.loads(server.delete_note("n3", choice))
                self.assertFalse(result["ok"])
                self.assertEqual((result["status"], result["error"]["code"]), (status, code))
                self.assertIn("n3", library)


class IdempotencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_sdk_injects_metadata_and_scopes_receipts_by_user(self):
        token = SimpleNamespace(subject="alice", scopes=[server.WRITE_SCOPE])
        ctx = server.Context(request_context=SimpleNamespace(meta={"nexus.study/idempotencyKey": "save"}))
        args = {"title": "title", "body": "body"}
        with (patch.object(server, "_current_user", return_value=token),
              patch.object(server, "_libraries", {}), patch.object(server, "_receipts", {})):
            specs = {t.name: t for t in await server.mcp.list_tools()}
            self.assertEqual(set(specs["add_note"].input_schema["properties"]), {"title", "body"})
            self.assertEqual(set(specs["delete_note"].input_schema["properties"]), {"note_id"})
            first = await server.mcp.call_tool("add_note", args, ctx)
            replay = await server.mcp.call_tool("add_note", args, ctx)
            self.assertEqual(first.content, replay.content)
            self.assertEqual(len(server._library(token)), 4)
            with self.assertRaises(server.ToolError):
                server.add_note("different", "body", ctx)
            token.subject = "bob"
            await server.mcp.call_tool("add_note", args, ctx)
            self.assertEqual(len(server._library(token)), 4)
