"""Shared layout revisions protect concurrent device edits without blocking local use."""
import tempfile
import unittest
from pathlib import Path
from fastapi import FastAPI
from fastapi.testclient import TestClient
from workspace_layouts import register_workspace_layout_routes

class Hub:
    async def broadcast(self, *_args): pass

class WorkspaceLayoutTests(unittest.TestCase):
    def test_revision_conflict_and_restart_preserve_winner(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'layout.json'
            def client():
                app = FastAPI()
                register_workspace_layout_routes(app, path=path, authorize=lambda _: None,
                    websocket_authorized=lambda _: True, requested_protocols=lambda _: [], hub=Hub(), now=lambda: 'now')
                return TestClient(app)
            first, second = client(), client()
            doc = {'workspaces': [{'id': 'w1', 'title': 'Research', 'paneCount': 3,
                'panes': {'primary': 'chat1', 'secondary': 'chat2', 'tertiary': None}, 'threePaneLayout': 'columns'}]}
            self.assertEqual(first.get('/api/workspace-layout').json()['revision'], 0)
            saved = first.put('/api/workspace-layout', json={'expected_revision': 0, 'document': doc})
            self.assertEqual(saved.status_code, 200)
            stale = second.put('/api/workspace-layout', json={'expected_revision': 0, 'document': {'workspaces': []}})
            self.assertEqual(stale.status_code, 409)
            self.assertEqual(stale.json()['detail'], saved.json())
            self.assertEqual(client().get('/api/workspace-layout').json(), saved.json())
            # An unchanged write does not create another revision or feedback loop.
            unchanged = first.put('/api/workspace-layout', json={'expected_revision': 1, 'document': doc})
            self.assertEqual(unchanged.json()['revision'], 1)
            cleared = first.put('/api/workspace-layout', json={'expected_revision': 1, 'document': {'workspaces': []}})
            self.assertEqual(cleared.json()['document']['workspaces'], [])
