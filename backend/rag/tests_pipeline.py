"""Unit tests for the verify verdict, the SSE framing and the chat view's
error paths. The LLM, the retriever and the ORM are stubbed."""
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from rag import views
from rag.orchestrator import graph
from rag.orchestrator.streaming import sse_step, sse_token


def _reply(text: str) -> dict:
    return {"choices": [{"message": {"content": text}}]}


def _parse_sse(raw: str) -> str:
    """Join the data of one event the way the SSE spec does."""
    event, rest = raw.split("\n\n", 1)
    assert rest == "", "a blank line inside the payload split the event"
    return "\n".join(
        line[len("data: "):] for line in event.split("\n") if line.startswith("data: ")
    )


class ParseVerdictTests(SimpleTestCase):
    def test_plain_object(self):
        self.assertEqual(
            graph.parse_verdict('{"valid": false, "reason": "r"}'), (False, "r"),
        )

    def test_fenced_rejection_is_still_a_rejection(self):
        fenced = '```json\n{"valid": false, "reason": "made up"}\n```'
        self.assertEqual(graph.parse_verdict(fenced), (False, "made up"))

    def test_string_false_is_false(self):
        self.assertEqual(graph.parse_verdict('{"valid": "false"}'), (False, ""))

    def test_no_verdict(self):
        for reply in ("", "looks fine", "[]", "{broken}"):
            self.assertIsNone(graph.parse_verdict(reply), reply)

    def test_object_without_valid_is_a_rejection(self):
        self.assertEqual(
            graph.parse_verdict('{"reason": "unsupported"}'), (False, "unsupported"),
        )


@override_settings(AGENT_MAX_VERIFY_RETRIES=2)
class VerifyLoopTests(SimpleTestCase):
    def _run(self, *replies):
        with (
            mock.patch.object(graph, "format_memory_for_prompt", return_value=""),
            mock.patch.object(graph, "retrieve_context", return_value=[]),
            mock.patch.object(
                graph, "chat_completion", side_effect=[_reply(r) for r in replies],
            ),
        ):
            return graph.run_pipeline(SimpleNamespace(id=1), "c", "Explain LoRA")

    def test_fenced_rejection_triggers_a_retry(self):
        state = self._run(
            "draft", '```json\n{"valid": false, "reason": "r"}\n```',
            "better", '{"valid": true, "reason": ""}',
        )
        self.assertEqual(state["final"], "better")
        self.assertTrue(state["verify_valid"])

    def test_spent_budget_is_not_reported_as_accepted(self):
        bad = '{"valid": false, "reason": "r"}'
        state = self._run("one", bad, "two", bad)
        self.assertEqual(state["final"], "two")
        event = sse_step("verify", {"final": "two"}, state)
        self.assertIn("not verified after 2", event)
        self.assertNotIn("accepted", event)


class SseTokenTests(SimpleTestCase):
    def test_multi_line_tokens_survive(self):
        for token in ("a ", "passage.\n\n1. ", "```\nx\n```"):
            self.assertEqual(_parse_sse(sse_token(token)), token)


class ChatViewTests(SimpleTestCase):
    def _post(self, body):
        request = APIRequestFactory().post("/api/rag/chat/", body, format="json")
        force_authenticate(request, user=SimpleNamespace(is_authenticated=True, pk=1))
        with mock.patch.object(views.ChatView, "throttle_classes", []):
            return views.ChatView.as_view()(request)

    def test_failed_regeneration_keeps_the_old_answer(self):
        body = {"regenerate_assistant_message_id": "11111111-1111-1111-1111-111111111111"}
        with (
            mock.patch.object(views, "get_object_or_404"),
            mock.patch.object(views, "Message") as message,
            mock.patch.object(views, "stream_pipeline", side_effect=ConnectionError("down")),
        ):
            out = b"".join(self._post(body).streaming_content).decode()
            message.objects.filter.return_value.delete.assert_not_called()
        self.assertIn("event: error", out)

    def test_non_string_message_is_coerced(self):
        with (
            mock.patch.object(views, "Conversation") as conversation,
            mock.patch.object(views, "Message") as message,
        ):
            conversation.objects.create.return_value.title = ""
            self.assertEqual(self._post({"message": 123}).status_code, 200)
            self.assertEqual(message.objects.create.call_args.kwargs["content"], "123")


class MemoryCreateTests(SimpleTestCase):
    def test_create_goes_through_the_audited_upsert(self):
        view = views.SemanticMemoryListView()
        view.request = SimpleNamespace(user="u")
        fact = {"category": "fact", "key": "k", "value": "v"}
        serializer = SimpleNamespace(validated_data=fact, instance=None)
        with mock.patch.object(views, "store_semantic", return_value="row") as store:
            view.perform_create(serializer)
        store.assert_called_once_with("u", **fact)
        self.assertEqual(serializer.instance, "row")
