"""Tests for the email path — the code that touches the real inbox.

All Gmail/GCS/LLM access is mocked; these run offline.
Run: python3 -m unittest discover tests
"""
import unittest
from unittest.mock import MagicMock, patch

from skills import email_manager


class TestRunEmailSummary(unittest.TestCase):
    def test_no_emails_returns_two_empty_lists(self):
        """Callers unpack a 2-tuple; the empty-inbox path must honor that contract."""
        with patch.object(email_manager, 'get_gmail_service', return_value=MagicMock()), \
             patch.object(email_manager, 'fetch_recent_emails', return_value=[]):
            result = email_manager.run_email_summary()
        self.assertEqual(result, ([], []))

    def test_no_service_returns_two_falsy_values(self):
        with patch.object(email_manager, 'get_gmail_service', return_value=None):
            classifications, raw_emails = email_manager.run_email_summary()
        self.assertFalse(classifications)
        self.assertFalse(raw_emails)


class TestSendEmailAllowlist(unittest.TestCase):
    def test_blocks_recipient_not_on_allowlist(self):
        service = MagicMock()
        with patch.object(email_manager, 'get_allowed_recipients',
                          return_value=['me@example.com']):
            result = email_manager.send_email(service, 'attacker@evil.com', 'subj', 'body')
        self.assertIsNone(result)
        service.users.assert_not_called()  # never even touched the Gmail API

    def test_blocks_everyone_when_allowlist_empty(self):
        """Fail-safe-empty: if the allowlist can't load, nothing sends (ADR 0003)."""
        service = MagicMock()
        with patch.object(email_manager, 'get_allowed_recipients', return_value=[]):
            result = email_manager.send_email(service, 'me@example.com', 'subj', 'body')
        self.assertIsNone(result)
        service.users.assert_not_called()

    def test_sends_to_allowlisted_recipient(self):
        service = MagicMock()
        send_call = service.users.return_value.messages.return_value.send
        send_call.return_value.execute.return_value = {'id': 'msg-123'}
        with patch.object(email_manager, 'get_allowed_recipients',
                          return_value=['me@example.com']):
            result = email_manager.send_email(service, 'me@example.com', 'subj', 'body')
        self.assertEqual(result, {'id': 'msg-123'})
        self.assertTrue(send_call.called)


class TestDraftReply(unittest.TestCase):
    def _service(self):
        service = MagicMock()
        service.users.return_value.messages.return_value.list.return_value \
            .execute.return_value = {'messages': [{'id': 'm1'}]}
        service.users.return_value.messages.return_value.get.return_value \
            .execute.return_value = {
                'threadId': 'thread9',
                'payload': {'headers': [
                    {'name': 'From', 'value': 'Omar <omar@x.com>'},
                    {'name': 'Subject', 'value': 'Trip plans?'},
                    {'name': 'Message-ID', 'value': '<abc@mail>'}]}}
        return service

    def test_creates_threaded_draft_and_sends_nothing(self):
        service = self._service()
        with patch.object(email_manager, 'get_gmail_service', return_value=service):
            msg = email_manager.draft_email_reply.invoke({
                'search_query': 'from:omar trip', 'body': 'Listings coming Friday!'})
        draft_call = service.users.return_value.drafts.return_value.create
        draft_call.assert_called_once()
        self.assertEqual(draft_call.call_args.kwargs['body']['message']['threadId'], 'thread9')
        service.users.return_value.messages.return_value.send.assert_not_called()
        self.assertIn('Nothing was sent', msg)

    def test_no_match_reports_cleanly(self):
        service = self._service()
        service.users.return_value.messages.return_value.list.return_value \
            .execute.return_value = {}
        with patch.object(email_manager, 'get_gmail_service', return_value=service):
            msg = email_manager.draft_email_reply.invoke({
                'search_query': 'from:nobody', 'body': 'x'})
        self.assertIn("Couldn't find", msg)


class TestAllowlistFailSafe(unittest.TestCase):
    def test_gcs_failure_falls_back_to_local_allowlist(self):
        """GCS unreachable + allow.json present → local list is used (ADR 0005)."""
        with patch.object(email_manager, '_cached_allowlist', None), \
             patch.dict('os.environ', {'ALLOWLIST_BUCKET_NAME': 'some-bucket'}), \
             patch('google.auth.default', side_effect=Exception('GCS down')), \
             patch.object(email_manager, '_load_local_allowlist',
                          return_value=['me@example.com']):
            result = email_manager.get_allowed_recipients()
        self.assertEqual(result, ['me@example.com'])

    def test_no_source_at_all_returns_empty_list(self):
        """GCS down AND no allow.json → EMPTY allowlist, never a permissive default."""
        with patch.object(email_manager, '_cached_allowlist', None), \
             patch.dict('os.environ', {'ALLOWLIST_BUCKET_NAME': 'some-bucket'}), \
             patch('google.auth.default', side_effect=Exception('GCS down')), \
             patch.object(email_manager, '_load_local_allowlist', return_value=None):
            result = email_manager.get_allowed_recipients()
        self.assertEqual(result, [])

    def test_no_bucket_configured_uses_local_allowlist(self):
        with patch.object(email_manager, '_cached_allowlist', None), \
             patch.dict('os.environ', {'ALLOWLIST_BUCKET_NAME': ''}), \
             patch.object(email_manager, '_load_local_allowlist',
                          return_value=['me@example.com']):
            result = email_manager.get_allowed_recipients()
        self.assertEqual(result, ['me@example.com'])

    def test_user_email_is_allowlist_fallback_without_allow_json(self):
        """Self-host convenience: USER_EMAIL stands in for allow.json."""
        import os
        allow_path = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(email_manager.__file__))), 'allow.json')
        with patch.dict('os.environ', {'USER_EMAIL': 'satvik@example.com'}), \
             patch('builtins.open', side_effect=FileNotFoundError):
            result = email_manager._load_local_allowlist()
        self.assertEqual(result, ['satvik@example.com'])


def _b64(text):
    import base64
    return base64.urlsafe_b64encode(text.encode()).decode()


def _gmail_msg(sender, subject, text):
    return {'payload': {
        'headers': [{'name': 'From', 'value': sender},
                    {'name': 'Subject', 'value': subject},
                    {'name': 'Date', 'value': 'Mon, 1 Jan 2026'}],
        'mimeType': 'text/plain', 'body': {'data': _b64(text)}}}


class TestReadEmailThread(unittest.TestCase):
    def _service(self, thread_messages):
        svc = MagicMock()
        users = svc.users.return_value
        users.messages.return_value.list.return_value.execute.return_value = {'messages': [{'id': 'm1'}]}
        users.messages.return_value.get.return_value.execute.return_value = {'threadId': 't1'}
        users.threads.return_value.get.return_value.execute.return_value = {'messages': thread_messages}
        return svc

    def test_returns_thread_contents(self):
        svc = self._service([_gmail_msg('Omar <r@x.com>', 'Project Tern', 'We should book flights for July.')])
        with patch('email_backend.using_app_password', return_value=False), \
             patch.object(email_manager, 'get_gmail_service', return_value=svc):
            out = email_manager.read_email_thread.invoke({'search_query': 'project x'})
        self.assertIn('Omar', out)
        self.assertIn('Project Tern', out)
        self.assertIn('book flights', out)

    def test_not_found_does_not_claim_no_access(self):
        svc = MagicMock()
        svc.users.return_value.messages.return_value.list.return_value.execute.return_value = {'messages': []}
        with patch('email_backend.using_app_password', return_value=False), \
             patch.object(email_manager, 'get_gmail_service', return_value=svc):
            out = email_manager.read_email_thread.invoke({'search_query': 'nope'})
        self.assertIn('no matching', out.lower())
        self.assertNotIn("can't access", out.lower())

    def test_no_service(self):
        with patch('email_backend.using_app_password', return_value=False), \
             patch.object(email_manager, 'get_gmail_service', return_value=None):
            out = email_manager.read_email_thread.invoke({'search_query': 'x'})
        self.assertIn("isn't available", out)

    def test_body_text_prefers_plain_then_strips_html(self):
        multipart = {'mimeType': 'multipart/alternative', 'body': {}, 'parts': [
            {'mimeType': 'text/plain', 'body': {'data': _b64('plain body')}},
            {'mimeType': 'text/html', 'body': {'data': _b64('<p>html body</p>')}}]}
        self.assertEqual(email_manager._body_text(multipart), 'plain body')
        html_only = {'mimeType': 'text/html', 'body': {'data': _b64('<b>Hello</b> there')}}
        self.assertIn('Hello', email_manager._body_text(html_only))


if __name__ == '__main__':
    unittest.main()
