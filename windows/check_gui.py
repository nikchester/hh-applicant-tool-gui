"""Offline GUI boundary tests. Only disposable profiles; no account or network IO."""

from contextlib import contextmanager, nullcontext, redirect_stdout
from io import StringIO
import builtins
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import requests
from urllib.parse import parse_qs, urlsplit

import gui
import gui_controller
import gui_profile
import gui_runtime
import gui_worker
import gui_owned_process
from gui_recovery import RecoveryMarker
from gui_protocol import (ACTIONS, Cancelled, ProtocolError, ReviewAdapter, ReviewState,
                          WorkerChannel, decode, encode, frame, validate_done)
from send import ApprovalGate
from reply_chats import ChatGate


def setUpModule():
    global NETWORK_BLOCK
    NETWORK_BLOCK = patch.object(requests.sessions.Session, "send", side_effect=AssertionError("No network in GUI checks"))
    NETWORK_BLOCK.start()


def tearDownModule():
    NETWORK_BLOCK.stop()


def source_worker_command():
    """CI/build environments provide dependencies in this interpreter, not repo venvs."""
    return [sys.executable, "-B", str(Path(__file__).with_name("gui.py").resolve()), "--worker"]


def run_session(session):
    # Lifecycle checks fake process creation, so source runtime discovery is a
    # separate boundary (covered explicitly below), not a fixture prerequisite.
    with patch("gui_controller.worker_command", return_value=source_worker_command()):
        session._run()


class Reader:
    def __init__(self):
        self.lines = queue.Queue()

    def readline(self, _limit=None):
        return self.lines.get(timeout=5)

    def put(self, data):
        self.lines.put(encode(data) if isinstance(data, dict) else data)


class Writer:
    def __init__(self, callback=lambda _data: None):
        self.callback, self.items = callback, []

    def write(self, text):
        data = decode(text)
        self.items.append(data)
        self.callback(data)

    def flush(self):
        pass


class FakeChannel:
    def __init__(self, decisions=()):
        self.decisions, self.reviews, self.events = iter(decisions), [], []

    def ask(self, payload):
        self.reviews.append(payload)
        return next(self.decisions)

    def event(self, name, value):
        self.events.append((name, value))

    def check(self):
        pass

    def sleep(self, _seconds):
        pass


class ProtocolChecks(unittest.TestCase):
    def test_completion_counts_and_unknown_outcomes_must_be_consistent(self):
        valid = {"success": False, "cancelled": False, "unknown": True,
                 "counts": {"attempts": 1, "http_success": 0, "captcha_rejections": 0}}
        self.assertEqual(validate_done(valid), valid)
        for invalid in ({**valid, "counts": []}, {**valid, "unknown": False},
                        {**valid, "counts": {"attempts": True, "http_success": 0, "captcha_rejections": 0}},
                        {**valid, "counts": {"attempts": 0, "http_success": 1, "captcha_rejections": 0}}):
            with self.assertRaises(ProtocolError):
                validate_done(invalid)

    def test_completion_network_host_is_a_bare_host_on_failure_only(self):
        base = {"success": False, "cancelled": False, "unknown": False,
                "counts": {"attempts": 0, "http_success": 0, "captcha_rejections": 0}}
        valid = {**base, "network": "chatik.hh.ru"}
        self.assertEqual(validate_done(valid), valid)
        for invalid in ({**base, "network": None}, {**base, "network": ""},
                        {**base, "network": "https://auth.openai.com/x?token=1"},
                        {**base, "network": "user@host"}, {**base, "network": "a" * 254},
                        {**valid, "success": True}):
            with self.assertRaises(ProtocolError):
                validate_done(invalid)

    def test_worker_reports_unanswered_host_and_forgets_it_after_an_answer(self):
        def run(answers):
            reader, writer = Reader(), Writer()
            reader.put(frame(uuid4().hex, "start", {"action": "resumes", "settings": {}}))
            sender = Mock(side_effect=answers)

            def dispatch(_action, _settings, _channel):
                for host in ("chatik.hh.ru", "api.hh.ru")[:len(answers)]:
                    try:
                        requests.Session().send(requests.Request(
                            "GET", f"https://user:SECRET@{host.upper()}/x?token=SECRET").prepare())
                    except requests.RequestException:
                        pass
                raise RuntimeError("stop")
            with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)), \
                 patch.object(requests.sessions.Session, "send", sender), patch("gui_worker.dispatch", dispatch):
                self.assertEqual(gui_worker.worker_main(reader, writer), 1)
            reader.put("")
            self.assertNotIn("SECRET", json.dumps(writer.items))
            return writer.items[-1]["payload"]

        self.assertEqual(run([requests.ReadTimeout("x")])["network"], "chatik.hh.ru")
        self.assertEqual(run([requests.ConnectionError("x")])["network"], "chatik.hh.ru")
        self.assertNotIn("network", run([requests.ReadTimeout("x"), Mock(status_code=200)]))

    def test_strict_envelope_and_malformed_data(self):
        valid = frame(uuid4().hex, "response", {"action": "yes", "text": ""})
        self.assertEqual(decode(encode(valid)), valid)
        for line in ("", "yes\n", "{}", "[]", "null", "{" * 2000,
                     encode(valid).replace('"v":1', '"v":true'),
                     encode(valid).replace('"v":1', '"v":2'),
                     encode(valid).replace('"v":1', '"v":1,"v":1'),
                     encode(valid).replace('"text":""', '"text":NaN'), "x" * (1024 * 1024 + 1)):
            with self.subTest(line=line[:80]), self.assertRaises(ProtocolError):
                decode(line)

    def test_stale_duplicate_wrong_run_and_eof_cancel(self):
        for bad in ("stale", "wrong_run", "duplicate", "eof", "output"):
            with self.subTest(bad=bad):
                reader, writer, run = Reader(), Writer(), uuid4().hex
                channel = WorkerChannel(reader, writer, run)
                pending = uuid4().hex
                channel.pending = pending
                good = frame(run, "response", {"action": "yes", "text": ""}, pending)
                if bad == "duplicate":
                    reader.put(good)
                    reader.put(good)
                elif bad == "eof":
                    reader.put("")
                elif bad == "output":
                    reader.put("Отправить? yes\n")
                else:
                    reader.put(frame(uuid4().hex if bad == "wrong_run" else run, "response", {},
                                     uuid4().hex if bad == "stale" else pending))
                channel.listen()
                self.assertTrue(channel.cancelled.wait(2))
                with self.assertRaises(Cancelled):
                    channel.check()

    def test_request_ids_one_shot_and_cancellation(self):
        run = uuid4().hex
        state = ReviewState(run)
        review = frame(run, "review", {"text": "Exact\nletter"})
        state.accept(review)
        response = state.respond("manual", "Updated\ntext")
        self.assertEqual(response["id"], review["id"])
        self.assertEqual(response["payload"]["text"], "Updated\ntext")
        with self.assertRaises(ProtocolError):
            state.respond("yes")
        with self.assertRaises(ProtocolError):
            state.accept(review)
        fresh = frame(run, "review", {"text": "Updated\ntext"})
        state.accept(fresh)
        state.cancel()
        with self.assertRaises(ProtocolError):
            state.respond("yes")
        with self.assertRaises(ProtocolError):
            state.accept(frame(run, "review"))

    def test_channel_approval_not_terminal_text(self):
        run, reader = uuid4().hex, Reader()
        writer = Writer(lambda data: reader.put(frame(run, "response", {"action": "yes", "text": ""}, data["id"])))
        channel = WorkerChannel(reader, writer, run)
        channel.listen()
        result = channel.ask({"kind": "application", "text": "literal yes is data"})
        self.assertEqual(result["action"], "yes")
        self.assertIsNone(channel.pending)
        reader.put("")

    def test_cancellation_interrupts_review_and_pause(self):
        reader, writer = Reader(), Writer()
        channel = WorkerChannel(reader, writer, uuid4().hex)
        channel.cancelled.set()
        with self.assertRaises(Cancelled):
            channel.ask({})
        with self.assertRaises(Cancelled):
            channel.sleep(86400)
        self.assertEqual(writer.items, [])


class ProfileChecks(unittest.TestCase):
    def test_round_robin_preserves_legacy_context_seam_and_forces_gui_facts_for_every_resume(self):
        from send_all import apply_round_robin
        contexts = []
        @contextmanager
        def legacy_context(resume_id, configured_id):
            contexts.append((resume_id, configured_id))
            yield
        tool = Mock()
        tool.get_resumes.return_value = [{"id": rid, "title": rid, "status": {"id": "published"}} for rid in ("r1", "r2")]
        tool.get_openai_settings.return_value = {}
        operation = SimpleNamespace(tool=tool)
        with patch("send_all.selected_resume_context", legacy_context), redirect_stdout(StringIO()):
            apply_round_robin(operation, "r1", {"r1": "Python", "r2": "Linux"}, lambda *_a, **_kw: iter(()))
        self.assertEqual(contexts, [("r1", "r1"), ("r2", "r1")])
        with patch("send_all.selected_resume_context", return_value=nullcontext()) as context, redirect_stdout(StringIO()):
            apply_round_robin(operation, "r1", {"r1": "Python", "r2": "Linux"}, lambda *_a, **_kw: iter(()), force_fetch=True)
        self.assertEqual([call.kwargs for call in context.call_args_list], [{"force_fetch": True}, {"force_fetch": True}])

    def test_preview_skipped_salary_and_senior_reasons_are_structured_without_generation(self):
        import preview
        import preview_hh
        from hh_applicant_tool.operations.apply_vacancies import Operation
        from hh_applicant_tool.ai.openai import OpenAIClient
        vacancies = [{"id": "1", "name": "Python", "salary": {"from": 400000, "currency": "RUR"}},
                     {"id": "2", "name": "Senior Python", "salary": {"from": 100000, "currency": "RUR"}}]
        observer = Mock()
        def main(_argv):
            self.assertEqual(list(Operation._get_vacancies(SimpleNamespace(api_client=None))), [])
            return 0
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
            gui_profile.initialize()
            gui_profile.set_model("offline")
            with patch.dict(os.environ, gui_worker.environment()), \
                 patch.object(Operation, "_get_vacancies", lambda *_a, **_kw: iter(vacancies)), \
                 patch.object(OpenAIClient, "complete") as complete, patch("preview_hh.main", main), \
                 patch("preview_hh.selected_resume_context", return_value=nullcontext()), redirect_stdout(StringIO()):
                preview_hh.run(preview.arguments(str(gui_profile.profile_dir()), "r", "Python"),
                               profile=gui_profile.profile_dir(), observer=observer)
            complete.assert_not_called()
        self.assertEqual([call.args[0] for call in observer.call_args_list], ["preview_skipped", "preview_skipped"])
        self.assertEqual([call.args[1]["vacancy"]["id"] for call in observer.call_args_list], ["1", "2"])
        self.assertTrue(all(call.args[1]["reason"] for call in observer.call_args_list))

    def test_gui_preview_reports_upstream_skip_flags_without_changing_terminal_path(self):
        import preview
        import preview_hh
        from hh_applicant_tool.operations.apply_vacancies import Operation
        for field, value in (("relations", ["applied"]),
                             ("archived", True), ("response_url", "https://example.invalid")):
            for structured in (False, True):
                with self.subTest(field=field, structured=structured), tempfile.TemporaryDirectory() as temp, \
                     patch("pathlib.Path.home", return_value=Path(temp)):
                    gui_profile.initialize()
                    vacancy = {"id": "1", "name": "Python", field: value}
                    observer = Mock() if structured else None
                    def main(_argv):
                        self.assertEqual(list(Operation._get_vacancies(SimpleNamespace(api_client=None))),
                                         [] if structured else [vacancy])
                        return 0
                    with patch.dict(os.environ, gui_worker.environment()), \
                         patch.object(Operation, "_get_vacancies", lambda *_a, **_kw: iter([vacancy])), \
                         patch("preview_hh.main", main), patch("preview_hh.selected_resume_context", return_value=nullcontext()), \
                         redirect_stdout(StringIO()):
                        preview_hh.run(preview.arguments(str(gui_profile.profile_dir()), "r", "Python"),
                                       profile=gui_profile.profile_dir(), observer=observer)
                    if structured:
                        self.assertEqual(observer.call_args.args[0], "preview_skipped")
                        self.assertTrue(observer.call_args.args[1]["reason"])

    def test_generic_profile_accepted_by_actual_send_validation_without_cli_redirection(self):
        import send
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
            gui_profile.initialize()
            gui_profile.set_model("offline-model")
            profile = gui_profile.profile_dir()
            argv = send.arguments(str(profile), "generic-resume", "Python")
            with patch.dict(os.environ, gui_worker.environment()):
                self.assertEqual(send.validate(argv, profile=profile).resume_id, "generic-resume")
                with self.assertRaises(SystemExit):
                    send.validate(argv)  # No silent change to the CLI's expected profile.

    def test_new_profile_is_generic_existing_cli_untouched(self):
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
            cli = Path(temp) / ".config/hh-applicant-tool-cli/config.toml"
            cli.parent.mkdir(parents=True)
            cli.write_text("sentinel", encoding="utf-8")
            path = gui_profile.initialize()
            text = path.read_text(encoding="utf-8")
            self.assertEqual(text, Path(__file__).with_name("config.example.toml").read_text(encoding="utf-8"))
            self.assertNotIn("history =", text)
            self.assertNotIn("cover_letter_resume_id", text)
            gui_profile.set_model('model"quoted')
            import tomllib
            self.assertEqual(tomllib.loads(path.read_text(encoding="utf-8"))["openai"]["default"]["model"], 'model"quoted')
            gui_profile.initialize()
            self.assertEqual(cli.read_text(encoding="utf-8"), "sentinel")
            self.assertEqual(gui_profile.read_searches(), {})

    def test_atomic_per_user_search_and_optional_load_path(self):
        from send_all import load_searches
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
            gui_profile.save_search("r1", 'Linux OR "support engineer"')
            gui_profile.save_search("r2", "Python")
            mapping = gui_profile.read_searches()
            self.assertEqual(set(mapping), {"r1", "r2"})
            self.assertEqual(load_searches(gui_profile.search_path()), mapping)
            with patch.dict(os.environ, {"HH_APPLICANT_TOOL_SEARCH_FILE": str(gui_profile.search_path())}):
                self.assertEqual(load_searches(), mapping)
            self.assertEqual(list(gui_profile.search_path().parent.iterdir()), [gui_profile.search_path()])
            for invalid in ({}, {"": "x"}, {"r": " "}, {"r": 2}, []):
                with self.assertRaises(ValueError):
                    gui_profile.validate_searches(invalid)
            with patch("gui_profile.os.replace", side_effect=OSError):
                with self.assertRaises(OSError):
                    gui_profile.save_search("r3", "new")
            self.assertEqual(gui_profile.read_searches(), mapping)

    def test_default_cli_profile_cannot_be_redirected_by_env(self):
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
            with patch.dict(os.environ, {"CONFIG_DIR": "untrusted"}):
                self.assertEqual(gui_profile.expected_profile(), Path(temp) / ".config/hh-applicant-tool-cli")
                with self.assertRaises(SystemExit):
                    gui_profile.expected_profile(Path(temp) / "arbitrary")

    def test_generic_facts_fetched_even_for_configured_id(self):
        from resume_context import selected_resume_context
        tool = Mock()
        tool.get_resumes.return_value = [{"id": "r", "status": {"id": "published"}}]
        tool.api_client.get.return_value = {"id": "r", "title": "Python", "skill_set": ["Python"]}
        with patch("resume_context.HHApplicantTool", return_value=tool):
            with selected_resume_context("r", "r"):
                pass
            tool.get_resumes.assert_not_called()
            with selected_resume_context("r", "r", force_fetch=True):
                pass
            tool.api_client.get.assert_called_once_with("/resumes/r")


class GateChecks(unittest.TestCase):
    def test_application_exact_payload_preserved_via_injected_review(self):
        text = "Точное письмо\nwith spacing  "
        channel = FakeChannel([{"action": "yes", "text": "ignored, not a replacement"}])
        sender = Mock(return_value=SimpleNamespace(status_code=200))
        gate = ApprovalGate("r", sender, approve=Mock(side_effect=AssertionError("No terminal")), review=ReviewAdapter(channel))
        gate.current = {"id": "123", "name": "Python", "salary": {"from": 100000, "currency": "RUR"}}
        gate.letter = text
        request = requests.Request("POST", "https://api.hh.ru/negotiations",
                                   data={"resume_id": "r", "vacancy_id": "123", "message": text}).prepare()
        body, headers = request.body, dict(request.headers)
        with redirect_stdout(StringIO()):
            gate.send(None, request)
        self.assertEqual(request.body, body)
        self.assertEqual(dict(request.headers), headers)
        self.assertEqual(channel.reviews[0]["text"], text)
        self.assertEqual(sender.call_count, 1)
        with self.assertRaises(SystemExit), redirect_stdout(StringIO()):
            gate.send(None, request)

    def test_application_review_offers_ai_rewrite_and_own_text(self):
        text = "Исходное письмо"
        channel = FakeChannel([{"action": "edit", "text": "короче"}, {"action": "manual", "text": "Своё  "},
                               {"action": "yes", "text": ""}])
        sender = Mock(return_value=SimpleNamespace(status_code=201))
        gate = ApprovalGate("r", sender, approve=Mock(side_effect=AssertionError("No terminal")),
                            review=ReviewAdapter(channel))
        gate.current = {"id": "123", "name": "Python", "salary": {"from": 100000, "currency": "RUR"}}
        gate.letter, gate.observer = text, channel.event
        gate.letter_source = (Mock(system_prompt=None), "Prompt", (), {}, gate.current)
        gate.original_complete = Mock(return_value="Короткое письмо")
        request = requests.Request("POST", "https://api.hh.ru/negotiations",
                                   data={"resume_id": "r", "vacancy_id": "123", "message": text}).prepare()
        with redirect_stdout(StringIO()):
            gate.send(None, request)
        self.assertEqual([review["kind"] for review in channel.reviews], ["application"] * 3)
        self.assertEqual([review["text"] for review in channel.reviews], [text, "Короткое письмо", "Своё  "])
        sent = sender.call_args.args[1]
        self.assertEqual(parse_qs(sent.body)["message"], ["Своё  "])
        # The "application" event counts a vacancy in the GUI: an edit does not repeat it.
        self.assertEqual([name for name, _ in channel.events], ["application"])

    def test_application_review_still_rejects_unknown_actions(self):
        for decision in ({"action": "submit", "text": ""}, {"action": "edit"}, {"action": "manual", "text": 5}):
            with self.subTest(decision=decision), self.assertRaises(ProtocolError):
                ReviewAdapter(FakeChannel([decision])).decision("application", "Letter", "Context")

    def make_chat(self, decisions, *, options=()):
        chat = SimpleNamespace(chat_id=123, reply_options=list(options), employer_name="Test", vacancy_name="Python",
            vacancy_url="https://hh.ru/vacancy/1", resume_title="Python", resume_id="r",
            contact_name="Test", reply_to_message="Question")
        channel = FakeChannel(decisions)
        gate = ChatGate(Mock(), review=ReviewAdapter(channel))
        operation = SimpleNamespace()
        gate.current, gate.operation, gate.generated = chat, operation, "Original"
        gate.check_fresh = Mock(return_value=[])
        gate.original_message = Mock(return_value="ok")
        return gate, operation, channel

    def test_manual_chat_edit_requires_fresh_review(self):
        gate, operation, channel = self.make_chat([
            {"action": "manual", "text": "Updated\nexact  "}, {"action": "yes", "text": ""}])
        with redirect_stdout(StringIO()):
            gate.message(operation, 123, "Original")
        self.assertEqual([r["text"] for r in channel.reviews], ["Original", "Updated\nexact  "])
        gate.original_message.assert_called_once_with(operation, 123, "Updated\nexact  ", refer_url=None)

    def test_ai_instruction_is_not_sent_and_needs_fresh_approval(self):
        gate, operation, channel = self.make_chat([
            {"action": "edit", "text": "make shorter"}, {"action": "yes", "text": ""}])
        gate.refine_candidate = Mock(return_value="Revised")
        with redirect_stdout(StringIO()):
            gate.message(operation, 123, "Original")
        gate.refine_candidate.assert_called_once_with("Original", [], instruction="make shorter")
        gate.original_message.assert_called_once_with(operation, 123, "Revised", refer_url=None)
        self.assertEqual(channel.reviews[-1]["text"], "Revised")

    def test_manual_chat_invalid_option_cannot_send(self):
        gate, operation, _ = self.make_chat([{"action": "manual", "text": "unknown"}], options=["Original", " No "])
        with redirect_stdout(StringIO()), self.assertRaises(SystemExit):
            gate.message(operation, 123, "Original")
        gate.original_message.assert_not_called()

    def test_cancel_during_edit_never_sends(self):
        gate, operation, channel = self.make_chat([{"action": "manual", "text": "Changed"}])
        original = channel.ask
        def ask(payload):
            if len(channel.reviews) == 1:
                raise Cancelled
            return original(payload)
        channel.ask = ask
        with redirect_stdout(StringIO()), self.assertRaises(Cancelled):
            gate.message(operation, 123, "Original")
        gate.original_message.assert_not_called()


class ConstructionChecks(unittest.TestCase):
    def test_every_actual_ui_launch_maps_to_the_intended_worker_action(self):
        for action in ACTIONS:
            with self.subTest(action=action):
                app = gui.Application.__new__(gui.Application)
                app.session = None
                app.model = SimpleNamespace(get=lambda: "offline-model")
                app.selected_id, app.save = Mock(return_value="r"), Mock(return_value=True)
                app.search = SimpleNamespace(get=lambda: "Python")
                app.all_resumes = SimpleNamespace(get=lambda: True)
                app.no_letter = SimpleNamespace(get=lambda: action == "auto")
                app.resumes, app.searches = [{"id": "r", "title": "Resume"}], {"r": "Python"}
                app.limit = SimpleNamespace(get=lambda: "2")
                app.minimum, app.maximum = SimpleNamespace(get=lambda: "60"), SimpleNamespace(get=lambda: "180")
                app.dialogs = Mock()
                app.check_recovery = Mock(return_value=True)
                app.dialogs.askyesno.return_value = True
                app.clear_review, app.replace_text = Mock(), Mock()
                app.context, app.letter, app.preview_box, app.status = Mock(), Mock(), Mock(), Mock()
                app.buttons, app.stop_button, app.force_button = [], Mock(), Mock()
                with patch("gui_profile.set_model"), patch("gui_controller.Session") as session:
                    app.launch(action)
                    self.assertEqual(session.call_args.args[0], action)
                    settings = session.call_args.args[1]
                    gui_worker.validate_start(frame(uuid4().hex, "start", {"action": action, "settings": settings}))
                    session.return_value.start.assert_called_once()
                    app.dialogs.showerror.assert_not_called()
                    if action in {"apply", "auto"}:  # #9: the switch reaches the worker.
                        self.assertIs(settings["no_letter"], action == "auto")
                    else:
                        self.assertNotIn("no_letter", settings)

    def test_no_letter_mode_needs_no_ai_and_starts_no_chatmock(self):
        from gui_steps import Progress, blocker
        ready = Progress(hh=True, resume=True, search=True)
        self.assertIsNotNone(blocker("apply", ready))  # Letters need AI and a model.
        for action in ("apply", "auto"):
            self.assertIsNone(blocker(action, Progress(hh=True, resume=True, search=True, no_letter=True)))
        self.assertIsNotNone(blocker("preview", Progress(hh=True, resume=True, search=True, no_letter=True)))
        self.assertIsNotNone(blocker("apply", Progress(resume=True, search=True, no_letter=True)))  # HH login stays.
        for no_letter in (True, False):
            with self.subTest(no_letter=no_letter):
                settings = gui_controller.action_settings("apply", resume="r", search="x", no_letter=no_letter)
                session, process, _, gateway = LifecycleChecks().make_session("apply")
                session.settings = settings
                process.stdout = StringIO(encode(frame(session.run, "done", {"success": True, "cancelled": False,
                    "unknown": False, "counts": {"attempts": 0, "http_success": 0, "captcha_rejections": 0}})))
                with patch("gui_controller.provider_uses_gateway", return_value=True):
                    run_session(session)
                self.assertEqual(gateway.start.called, not no_letter)
        bad = gui_controller.action_settings("apply", resume="r", search="x") | {"no_letter": "yes"}
        with self.assertRaises(ProtocolError):
            gui_worker.validate_start(frame(uuid4().hex, "start", {"action": "apply", "settings": bad}))

    def test_worker_without_letter_needs_neither_key_nor_model(self):
        reader, writer = Reader(), Writer()
        settings = gui_controller.action_settings("apply", resume="r", search="Python", no_letter=True)
        reader.put(frame(uuid4().hex, "start", {"action": "apply", "settings": settings}))
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)), \
             patch("ai_provider.read_key", return_value=None), \
             patch("gui_worker.dispatch", return_value=0) as dispatch:
            gui_profile.set_provider("https://api.example.com/v1")  # A key provider without a key.
            self.assertEqual(gui_worker.worker_main(reader, writer), 0)
            dispatch.assert_called_once()
        reader.put("")

    def test_no_letter_option_is_kept_in_the_profile(self):
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
            self.assertIs(gui_profile.read_option("no_letter"), False)
            gui_profile.save_option("no_letter", True)
            self.assertIs(gui_profile.read_option("no_letter"), True)
            gui_profile.options_path().write_text("{broken", encoding="utf-8")
            self.assertIs(gui_profile.read_option("no_letter"), False)
            for name, value in (("unknown", True), ("no_letter", "yes")):
                with self.assertRaises(ValueError):
                    gui_profile.save_option(name, value)

    def test_all_resume_launch_refuses_before_session_when_a_search_is_missing(self):
        for action in ("apply", "auto"):
            with self.subTest(action=action):
                app = gui.Application.__new__(gui.Application)
                app.session = None
                app.model = SimpleNamespace(get=lambda: "offline-model")
                app.selected_id, app.save = Mock(return_value="r"), Mock(return_value=True)
                app.search = SimpleNamespace(get=lambda: "Python")
                app.all_resumes = SimpleNamespace(get=lambda: True)
                app.resumes = [{"id": "r", "title": "First"}, {"id": "s", "title": "Second"}]
                app.searches = {"r": "Python"}
                app.no_letter = SimpleNamespace(get=lambda: False)
                app.dialogs = Mock()
                app.check_recovery = Mock(return_value=True)
                with patch("gui_profile.set_model"), patch("gui_controller.Session") as session:
                    app.launch(action)
                    session.assert_not_called()
                message = app.dialogs.showerror.call_args.args[1]
                self.assertIn("Second", message)
                self.assertNotIn("First", message)

    def test_all_action_mapping_and_start_validation(self):
        for action in ACTIONS:
            settings = gui_controller.action_settings(action, resume="r", search='Python OR "support"', consent=True)
            self.assertEqual(gui_worker.validate_start(frame(uuid4().hex, "start", {"action": action, "settings": settings})), (action, settings))
        with self.assertRaises(ValueError):
            gui_controller.action_settings("upstream apply")
        for settings in ({}, {"resume": "r", "search": "x", "all": True, "limit": 2, "min_pause": 0, "max_pause": 1, "consent": True}):
            with self.assertRaises((ProtocolError, ValueError)):
                gui_worker.validate_start(frame(uuid4().hex, "start", {"action": "auto", "settings": settings}))
        settings = gui_controller.action_settings("auto", resume="r", search="x")
        with self.assertRaises(ProtocolError):
            gui_worker.validate_start(frame(uuid4().hex, "start", {"action": "auto", "settings": settings}))

    def test_frozen_and_source_invocations_no_credentials(self):
        with patch.object(sys, "frozen", True, create=True):
            self.assertEqual(gui_runtime.worker_command(), [sys.executable, "--worker"])
            self.assertEqual(gui_runtime.worker_command("--gateway-worker"), [sys.executable, "--gateway-worker"])
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            module = root / "windows/gui_runtime.py"
            with patch.object(sys, "frozen", False, create=True), patch.object(gui_runtime, "__file__", str(module)), \
                 patch.object(Path, "is_file", autospec=True, return_value=True) as exists:
                for mode, action, runtime in (("--worker", None, "hh"),
                                             ("--worker", "chatgpt_login", "chatmock"),
                                             ("--gateway-worker", None, "chatmock")):
                    command = gui_runtime.worker_command(mode, action=action)
                    python = root / "venvs" / runtime / "Scripts/python.exe"
                    self.assertEqual(command, [str(python), "-u", str(root / "windows/gui.py"), mode])
                    self.assertEqual(exists.call_args.args, (python,))
        with self.assertRaises(ValueError):
            gui_runtime.worker_command("--apply")
        self.assertEqual(gui_runtime.MUTEX_NAME, "Local\\hh-applicant-tool-gui-run")

    def test_entrypoint_routes_before_creating_tk(self):
        with patch("gui_worker.worker_main", return_value=0) as worker:
            self.assertEqual(gui.main(["--worker"]), 0)
            worker.assert_called_once_with()
        with patch("gui_runtime.gateway_main", return_value=0) as worker:
            self.assertEqual(gui.main(["--gateway-worker"]), 0)
            worker.assert_called_once_with()
        self.assertEqual(gui.main(["--unknown"]), 2)

    def test_worker_parser_commands_do_not_depend_on_loose_operation_files(self):
        from hh_applicant_tool import tool
        original = tool.iter_modules
        with gui_worker.hh_parser_modules():
            parser = tool.HHApplicantTool._create_parser()
            for command in ("authorize", "apply", "reply-chats"):
                self.assertTrue(callable(parser.parse_args([command]).operation_run))
        self.assertIs(tool.iter_modules, original)

    def test_dispatch_only_guarded_application_and_reply_routes(self):
        import send, reply_chats, preview, list_resumes
        channel = FakeChannel()
        cases = (("preview", preview, "run"), ("apply", send, "run"), ("auto", send, "run"),
                 ("chats", reply_chats, "run"), ("resumes", list_resumes, "run"))
        for action, module, name in cases:
            with self.subTest(action=action), patch.object(module, name, return_value=0) as run:
                settings = gui_controller.action_settings(action, resume="r", search="Python", all_resumes=False, consent=True)
                self.assertEqual(gui_worker.dispatch(action, settings, channel), 0)
                self.assertEqual(run.call_args.kwargs["profile"], gui_profile.profile_dir())
                if action == "apply":
                    self.assertIs(run.call_args.kwargs["gate_factory"].func, ApprovalGate)
                if action == "chats":
                    self.assertIsInstance(run.call_args.kwargs["review"], ReviewAdapter)

    def test_hh_auth_module_input_only_no_secrets_in_argv(self):
        original = builtins.input
        channel = FakeChannel([{"action": "submit", "text": "test@example.invalid"}, {"action": "submit", "text": "123456"}])
        def fake_main(argv):
            from hh_applicant_tool.operations import authorize
            self.assertEqual(authorize.input("ignored"), "test@example.invalid")
            self.assertEqual(authorize.input("ignored"), "123456")
            self.assertNotIn("123456", " ".join(argv))
            self.assertNotIn("test@example.invalid", " ".join(argv))
            self.assertIs(builtins.input, original)
            return 0
        with patch("gui_worker.version", return_value="2.3.7"), patch("hh_applicant_tool.main.main", fake_main):
            self.assertEqual(gui_worker.hh_login(channel), 0)
        self.assertIs(builtins.input, original)

    def test_worker_exception_is_sanitized_and_unknown_send_reported(self):
        reader, writer = Reader(), Writer()
        reader.put(frame(uuid4().hex, "start", {"action": "resumes", "settings": {}}))
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)), \
             patch("gui_worker.dispatch", side_effect=RuntimeError("SECRET must not leak")):
            self.assertEqual(gui_worker.worker_main(reader, writer), 1)
        reader.put("")
        self.assertEqual(writer.items[-1]["type"], "done")
        self.assertFalse(writer.items[-1]["payload"]["success"])
        self.assertNotIn("SECRET", json.dumps(writer.items))

    def test_resumes_load_without_click_only_after_hh_sign_in(self):
        app = gui.Application.__new__(gui.Application)
        app.root, app.launch, app.resumes, app.session = Mock(), Mock(), [], None
        app.signed_hh = False
        app.auto_load_resumes()
        app.launch.assert_not_called()
        app.signed_hh, app.session = True, object()
        app.auto_load_resumes()
        app.launch.assert_not_called()
        app.root.after.assert_called_once_with(1000, app.auto_load_resumes)
        app.session = None
        app.auto_load_resumes()
        app.launch.assert_called_once_with("resumes")
        app.resumes = [{"id": "r", "title": "DevOps"}]
        app.auto_load_resumes()
        app.launch.assert_called_once()

    def test_worker_reports_own_stop_reason_but_hides_upstream_exit(self):
        import preview_hh
        def own(_action, _settings, _channel):
            preview_hh.check_letter_level("Готов на позицию миддл", {"name": "DevOps"})
        def upstream(_action, _settings, _channel):
            exec(compile("raise SystemExit('SECRET upstream')", "C:/elsewhere/upstream.py", "exec"))
        for dispatch, expected in ((own, "Письмо упоминает уровень джун/миддл для вакансии без Senior/Lead"),
                                   (upstream, None)):
            with self.subTest(expected=expected):
                reader, writer = Reader(), Writer()
                reader.put(frame(uuid4().hex, "start", {"action": "resumes", "settings": {}}))
                with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)),                      patch("gui_worker.dispatch", dispatch):
                    self.assertEqual(gui_worker.worker_main(reader, writer), 1)
                reader.put("")
                stopped = [item["payload"]["data"] for item in writer.items
                           if item["type"] == "event" and item["payload"]["name"] == "stopped"]
                self.assertEqual(stopped, [expected] if expected else [])
                self.assertNotIn("SECRET", json.dumps(writer.items))

    def test_worker_preserves_transport_payload_and_reports_uncertain_post_once(self):
        for failure in (False, True):
            with self.subTest(failure=failure):
                reader, writer = Reader(), Writer()
                reader.put(frame(uuid4().hex, "start", {"action": "resumes", "settings": {}}))
                request = requests.Request("POST", "https://api.hh.ru/negotiations",
                    data={"resume_id": "r", "vacancy_id": "1", "message": "Exact\n  letter"}).prepare()
                response = requests.Response()
                response.status_code = 201
                response._content = b"{}"
                sender = Mock(side_effect=requests.ReadTimeout("SECRET") if failure else None,
                              return_value=response)
                def dispatch(_action, _settings, _channel):
                    print("yes SECRET ordinary output is discarded")
                    requests.Session().send(request, timeout=(2, 7), allow_redirects=False, verify=True)
                    return 0
                with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)), \
                     patch.object(requests.sessions.Session, "send", sender), patch("gui_worker.dispatch", dispatch):
                    self.assertEqual(gui_worker.worker_main(reader, writer), 1 if failure else 0)
                reader.put("")
                sender.assert_called_once()
                self.assertIs(sender.call_args.args[1], request)
                self.assertEqual(sender.call_args.kwargs, {"timeout": (2, 7), "allow_redirects": False, "verify": True})
                done = writer.items[-1]["payload"]
                self.assertEqual(done["unknown"], failure)
                self.assertEqual(done["counts"]["attempts"], 1)
                self.assertEqual(done["counts"]["http_success"], 0 if failure else 1)
                self.assertNotIn("SECRET", json.dumps(writer.items))
                # The GUI counter gets HH-accepted sends, not attempts (#8).
                counts = [item["payload"]["data"] for item in writer.items
                          if item["type"] == "event" and item["payload"]["name"] == "counts"]
                self.assertEqual(counts, [{"attempts": 1, "http_success": 0 if failure else 1,
                                           "captcha_rejections": 0}])

    def test_worker_reports_counts_after_a_rejected_send(self):
        reader, writer = Reader(), Writer()
        reader.put(frame(uuid4().hex, "start", {"action": "resumes", "settings": {}}))
        response = requests.Response()
        response.status_code = 400
        response._content = b"{}"
        request = requests.Request("POST", "https://api.hh.ru/negotiations", data={"message": "x"}).prepare()
        def dispatch(_action, _settings, _channel):
            requests.Session().send(request)
            return 0
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)), \
             patch.object(requests.sessions.Session, "send", Mock(return_value=response)), \
             patch("gui_worker.dispatch", dispatch):
            gui_worker.worker_main(reader, writer)
        reader.put("")
        counts = [item["payload"]["data"] for item in writer.items
                  if item["type"] == "event" and item["payload"]["name"] == "counts"]
        self.assertEqual(counts, [{"attempts": 1, "http_success": 0, "captcha_rejections": 0}])

    def test_worker_cancel_before_transport_cannot_start_network_request(self):
        reader, writer = Reader(), Writer()
        reader.put(frame(uuid4().hex, "start", {"action": "resumes", "settings": {}}))
        def dispatch(_action, _settings, channel):
            channel.cancelled.set()
            requests.Session().send(requests.Request("GET", "https://api.hh.ru/resumes/mine").prepare())
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)), \
             patch.object(requests.sessions.Session, "send") as sender, patch("gui_worker.dispatch", dispatch):
            self.assertEqual(gui_worker.worker_main(reader, writer), 1)
            sender.assert_not_called()
        reader.put("")
        self.assertTrue(writer.items[-1]["payload"]["cancelled"])

    def test_worker_requires_configured_model_before_generation(self):
        reader, writer = Reader(), Writer()
        settings = gui_controller.action_settings("preview", resume="r", search="Python")
        reader.put(frame(uuid4().hex, "start", {"action": "preview", "settings": settings}))
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)), \
             patch("gui_worker.dispatch") as dispatch:
            self.assertEqual(gui_worker.worker_main(reader, writer), 1)
            dispatch.assert_not_called()
        reader.put("")
        self.assertFalse(writer.items[-1]["payload"]["success"])

    def test_chatgpt_adapter_emits_structured_device_data_not_print_scraping(self):
        import sys
        from types import ModuleType
        channel = FakeChannel()
        response = SimpleNamespace(status_code=200, json=lambda: {"user_code": "offline-code"})
        oauth = SimpleNamespace(DEFAULT_ISSUER="https://auth.openai.com", requests=SimpleNamespace(post=Mock(return_value=response)),
                                time=SimpleNamespace())
        def login(client, *, verbose):
            self.assertEqual(client, "public-client-id")
            self.assertFalse(verbose)
            oauth.requests.post("https://auth.openai.com/api/accounts/deviceauth/usercode", json={"client_id": client})
            return True
        oauth.run_device_code_login = login
        package, config = ModuleType("chatmock"), ModuleType("chatmock.config")
        package.oauth, config.CLIENT_ID_DEFAULT = oauth, "public-client-id"
        with patch.dict(sys.modules, {"chatmock": package, "chatmock.config": config}), \
             patch("gui_worker.version", return_value="1.40"), patch("gui_chatmock_auth.install") as install:
            gui_worker.chatgpt_login(channel)
            install.return_value.require_auth.assert_called_once_with()
        self.assertEqual(channel.events, [("device", {"url": "https://auth.openai.com/codex/device", "code": "offline-code"})])

    def test_all_resume_generic_dispatch_does_not_require_personal_default_id(self):
        import send
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
            gui_profile.save_search("generic-resume", "Python")
            with patch.dict(os.environ, gui_worker.environment()), patch.object(send, "run", return_value=0) as run:
                gui_worker.dispatch("apply", gui_controller.action_settings("apply", resume="generic-resume", search="Python",
                                                                           all_resumes=True), FakeChannel())
            argv = run.call_args.args[0]
            self.assertIn("--resume-id=generic-resume", argv)
            self.assertTrue(run.call_args.kwargs["all_resumes"])

    def test_windowed_std_handles_attached_before_worker_import(self):
        with patch("gui_runtime.attach_standard_streams") as attach, patch("gui_worker.worker_main", return_value=0):
            self.assertEqual(gui.main(["--worker"]), 0)
            attach.assert_called_once_with()

    def test_real_source_worker_rejects_malformed_start_without_profile_or_network(self):
        result = subprocess.run(source_worker_command(), input="{}\n", capture_output=True,
            encoding="utf-8", timeout=15, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            **gui_runtime.process_options())
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")

    def test_clean_checkout_without_repo_runtimes_keeps_offline_checks_independent(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(sys, "frozen", False, create=True), \
             patch.object(gui_runtime, "__file__", str(Path(temp) / "windows/gui_runtime.py")), \
             patch.object(Path, "is_file", autospec=True, return_value=False):
            for mode, action in (("--worker", None), ("--worker", "chatgpt_login"), ("--gateway-worker", None)):
                with self.assertRaisesRegex(RuntimeError, "runtime is missing"):
                    gui_runtime.worker_command(mode, action=action)
            # The production refusal above must not prevent real offline worker
            # boot or mocked controller lifecycle tests in a unified CI venv.
            self.test_real_source_worker_rejects_malformed_start_without_profile_or_network()
            LifecycleChecks().test_clean_completion_and_gateway_ownership()

    @unittest.skipUnless(os.name == "nt", "Windows inherited handles")
    def test_windowed_bootloader_missing_stdio_recovers_actual_private_pipes(self):
        import sys
        code = ("import sys; sys.path.insert(0, " + repr(str(Path(__file__).resolve().parent)) + "); "
                "sys.stdin = sys.stdout = sys.stderr = None; "
                "from gui_runtime import attach_standard_streams; attach_standard_streams(); "
                "sys.stdout.write('private pipe ready\\n'); sys.stdout.flush(); "
                "import gui; raise SystemExit(gui.main(['--worker']))")
        result = subprocess.run([sys.executable, "-B", "-c", code], input="{}\n", capture_output=True,
            encoding="utf-8", timeout=15, **gui_runtime.process_options())
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "private pipe ready\n")
        self.assertEqual(result.stderr, "")

    def test_real_tk_widgets_construct_with_only_a_disposable_profile(self):
        import tkinter as tk
        from tkinter import ttk
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest("Tk display unavailable: " + type(error).__name__)
        root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
                app = gui.Application(root, tk, ttk, Mock())
                root.update_idletasks()
                self.assertEqual(str(app.yes["state"]), "disabled")
                self.assertEqual(str(app.submit["state"]), "disabled")
                self.assertEqual(app.previews, [])
                self.assertIsNone(app.session)
                app.session = gui_controller.Session("preview", {})
                app.handle_frame(frame(app.session.run, "event", {"name": "preview_skipped", "data": {
                    "vacancy": {"id": "1", "name": "Example"}, "reason": "salary ceiling", "number": 1}}))
                self.assertEqual(app.letter.get("1.0", "end-1c"), "Пропущена: salary ceiling")
                self.assertEqual(app.previews[0]["reason"], "salary ceiling")
                self.assertEqual(str(app.yes["state"]), "disabled")
                session = gui_controller.Session("chats", {})
                app.session = session
                review = frame(session.run, "review", {"kind": "chat", "context": "Question",
                    "text": "Original exact text", "options": []})
                app.handle_frame(review)
                self.assertEqual(app.letter.get("1.0", "end-1c"), "Original exact text")
                self.assertEqual(str(app.yes["state"]), "normal")
                self.assertEqual(str(app.letter["state"]), "normal")  # #17: edited in place.
                app.letter.delete("1.0", "end")
                app.letter.insert("1.0", "Updated\nexact  ")
                app.approve()
                response = session.outgoing.get_nowait()
                self.assertEqual(response["id"], review["id"])
                self.assertEqual(response["payload"], {"action": "manual", "text": "Updated\nexact  "})
                self.assertEqual(str(app.yes["state"]), "disabled")
                self.assertEqual(str(app.letter["state"]), "disabled")
                self.assertEqual(app.letter.get("1.0", "end-1c"), "Updated\nexact  ")  # Shows what went.
                self.assertIsNone(session.state.pending)
                # The worker shows the own text again; it changed in a moment, so it is shown, not sent.
                changed = frame(session.run, "review", {"kind": "chat", "context": "Question",
                    "text": "Updated\nexact", "options": []})
                app.handle_frame(changed)
                self.assertTrue(session.outgoing.empty())
                with self.assertRaises(ProtocolError):
                    app.handle_frame(frame(session.run, "event", {"name": "letter", "data": {
                        "vacancy": {}, "text": "Unreviewed replacement"}}))
                self.assertEqual(app.letter.get("1.0", "end-1c"), "Updated\nexact")
                app.approve()  # Unchanged field: a plain yes.
                response = session.outgoing.get_nowait()
                self.assertEqual(response["id"], changed["id"])
                self.assertEqual(response["payload"], {"action": "yes", "text": ""})
        finally:
            root.destroy()

    def test_real_tk_review_of_an_application_without_a_letter(self):
        import tkinter as tk
        from tkinter import ttk
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest("Tk display unavailable: " + type(error).__name__)
        root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
                app = gui.Application(root, tk, ttk, Mock())
                self.assertIs(app.no_letter.get(), False)
                app.no_letter.set(True)  # The switch is kept for the next start.
                self.assertIs(gui_profile.read_option("no_letter"), True)
                app.session = gui_controller.Session("apply", {})
                app.handle_frame(frame(app.session.run, "review", {"kind": "application", "context": "Vacancy",
                    "text": "", "options": []}))
                self.assertIn("без сопроводительного письма", str(app.letter_label["text"]))
                self.assertEqual(str(app.yes["text"]), "Отправить отклик")
                self.assertFalse(app.chat_frame.winfo_manager())  # Nothing to rewrite.
                self.assertEqual(str(app.yes["state"]), "normal")
                self.assertEqual(str(app.letter["state"]), "disabled")  # #17: no letter to edit.
                app.approve()
                response = app.session.outgoing.get_nowait()
                self.assertEqual(response["payload"], {"action": "yes", "text": ""})
        finally:
            root.destroy()

    def make_logs(self, root):
        """A state folder with the journal, run logs and files that must never leave it."""
        import time as time_module
        (root / "log").mkdir(parents=True)
        (root / "run").mkdir()
        (root / "chatmock").mkdir()
        home = r"C:\Users\Иван"
        (root / "log/gui.log.1").write_text("2026-11-20 10:00:00  старая строка\n", encoding="utf-8")
        (root / "log/gui.log").write_text(
            "2026-11-23 16:00:00  Запуск: автоотклики\n"
            "2026-11-23 16:01:00  Отклонённое письмо: Привет, мой телеграм @ivan\n"
            "2026-11-23 16:07:53  ChatMock diagnostic log preserved: " + home + r"\.local\state\run\x.log" + "\n",
            encoding="utf-8")
        chatmock = root / ("run/chatmock-" + "a" * 32 + ".err.log")
        chatmock.write_text("POST /v1/chat/completions 200\nAuthorization: Bearer abcdefghijklmnop\n",
                            encoding="utf-8")
        chats = root / ("run/hh-chats-" + "b" * 32 + ".jsonl")
        chats.write_text(json.dumps({"event": "run_started", "path": home + r"\x",
                                     "access_token": "USERSECRETTOKEN"}) + "\n", encoding="utf-8")
        for name in ("token.json", "config.toml", "run/notes.txt", "chatmock/auth.json",
                     "run/chatmock-short.err.log"):
            (root / name).write_text("SECRET-FILE", encoding="utf-8")
        old = time_module.time() - 3600
        os.utime(chatmock, (old, old))
        return home

    def test_log_bundle_takes_only_logs_and_hides_private_text(self):
        import log_bundle
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            home = self.make_logs(root)
            names = [name for name, _path in log_bundle.log_files(root)]
            self.assertEqual(sorted(names), sorted([
                "log/gui.log", "log/gui.log.1", "run/chatmock-" + "a" * 32 + ".err.log",
                "run/hh-chats-" + "b" * 32 + ".jsonl"]))
            self.assertEqual(names[-1], "run/chatmock-" + "a" * 32 + ".err.log")  # The oldest last.
            target = root / "out" / "logs.zip"
            target.parent.mkdir()
            written, left_out = log_bundle.write_zip(target, "Отчёт " + home, root=root, home=home)
            self.assertEqual((written, left_out), (4, []))
            self.assertEqual(list(target.parent.iterdir()), [target])  # No .part file stays.
            import zipfile
            with zipfile.ZipFile(target) as archive:
                self.assertEqual(sorted(archive.namelist()), sorted(["report.txt", *names]))
                text = "\n".join(archive.read(name).decode("utf-8") for name in archive.namelist())
            self.assertEqual(text.count("SECRET-FILE"), 0)
            for private in ("Иван", "@ivan", "abcdefghijklmnop", "USERSECRETTOKEN"):
                self.assertNotIn(private, text)
            self.assertIn("Отчёт ~", text)
            self.assertIn(r"~\.local\state\run\x.log", text)
            self.assertIn("Отклонённое письмо: [скрыто]", text)
            self.assertIn("Bearer [скрыто]", text)
            self.assertIn("POST /v1/chat/completions 200", text)

            copied = log_bundle.clipboard_text("Отчёт", root=root, home=home)
            self.assertTrue(copied.startswith("Отчёт\n"))
            self.assertLess(copied.index("===== log/gui.log"), copied.index("===== run/"))
            self.assertIn("старая строка", copied)
            self.assertNotIn("Иван", copied)
            self.assertNotIn("SECRET-FILE", copied)
            small = log_bundle.clipboard_text("Отчёт", root=root, home=home, limit=400)
            self.assertLessEqual(len(small), 700)  # The limit plus the list of what did not fit.
            self.assertIn("===== не поместились =====", small)
            self.assertIn("Сохранить логи в файл", small)

            with patch.object(log_bundle, "MAX_FILE", 20):
                self.assertIn("[начало файла обрезано", log_bundle._read(root / "log/gui.log"))
            with patch.object(log_bundle, "MAX_ZIP_TEXT", 100):
                written, left_out = log_bundle.write_zip(target, "Отчёт", root=root, home=home)
            self.assertLess(written, 4)
            with zipfile.ZipFile(target) as archive:
                self.assertIn("left-out.txt", archive.namelist())
        with tempfile.TemporaryDirectory() as temp:
            self.assertEqual(log_bundle.log_files(Path(temp) / "missing"), [])

    def test_real_tk_journal_copies_and_saves_every_log(self):
        import tkinter as tk
        from tkinter import ttk
        import zipfile
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest("Tk display unavailable: " + type(error).__name__)
        root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
                state = Path(temp) / ".local/state/hh-applicant-tool-gui"
                self.make_logs(state)
                app = gui.Application(root, tk, ttk, Mock())
                app.stop_reason = "Stopped after HTTP 404 for GET https://api.hh.ru/vacancies/1"
                import log_bundle

                def run_now(work, done):
                    try:
                        done(work(), None)
                    except Exception as error:
                        done(None, error)
                app.run_in_background = run_now
                app.open_log()
                # The ZIP itself goes on the clipboard through PowerShell; the path rides in the environment.
                with patch("subprocess.run") as run:
                    app.log_copy_button.invoke()
                command, env = run.call_args.args[0], run.call_args.kwargs["env"]
                self.assertEqual(command[:2], ["powershell.exe", "-NoProfile"])
                self.assertEqual(command[-1], "Set-Clipboard -LiteralPath $env:HH_LOG_ZIP")
                copied_zip = Path(env["HH_LOG_ZIP"])
                self.assertEqual(copied_zip.parent, state / "reports")
                with zipfile.ZipFile(copied_zip) as archive:
                    self.assertIn("Причина: Stopped after HTTP 404", archive.read("report.txt").decode("utf-8"))
                    self.assertIn("run/hh-chats-" + "b" * 32 + ".jsonl", archive.namelist())
                self.assertEqual(str(app.log_copy_button["text"]), "Скопировано ✓")
                self.assertIn("Архив со всеми логами скопирован", app.status.get())
                # Only the newest copies stay.
                for number in range(log_bundle.KEEP_COPIES + 2):
                    with patch.object(log_bundle, "default_name", return_value=f"hh-logs-2026010{number}.zip"), \
                            patch("subprocess.run"):
                        app.copy_all_logs()
                kept = sorted(path.name for path in (state / "reports").iterdir())
                self.assertEqual(len(kept), log_bundle.KEEP_COPIES)
                self.assertIn(copied_zip.name, kept)  # Today's name sorts after the January ones.
                # Without the file clipboard the logs go as text.
                with patch("subprocess.run", side_effect=OSError("no powershell")):
                    app.copy_all_logs()
                copied = root.clipboard_get()
                self.assertIn("===== log/gui.log =====", copied)
                self.assertIn("===== run/hh-chats-", copied)
                self.assertIn("логи скопированы текстом", app.status.get())
                target = Path(temp) / "Desktop" / "logs.zip"
                target.parent.mkdir()
                with patch.object(app, "ask_log_path", return_value=str(target)), \
                        patch("subprocess.Popen") as popen:
                    app.log_save_button.invoke()
                with zipfile.ZipFile(target) as archive:
                    self.assertIn("report.txt", archive.namelist())
                    self.assertIn("log/gui.log", archive.namelist())
                self.assertEqual(popen.call_args.args[0], ["explorer", "/select,", str(target)])
                self.assertIn("Логи сохранены", app.status.get())
                with patch.object(app, "ask_log_path", return_value=""), patch("subprocess.Popen") as popen:
                    app.save_all_logs()  # Cancelled dialog: nothing happens.
                popen.assert_not_called()
                with patch.object(app, "ask_log_path", return_value=str(Path(temp) / "missing/x.zip")):
                    app.save_all_logs()
                self.assertIn("Не удалось сохранить логи", app.status.get())
        finally:
            root.destroy()

    def test_update_channel_option_accepts_only_known_channels(self):
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
            self.assertIsNone(gui_profile.read_option("update_channel"))
            gui_profile.save_option("no_letter", True)
            gui_profile.save_option("update_channel", "beta")
            self.assertEqual(gui_profile.read_option("update_channel"), "beta")
            self.assertIs(gui_profile.read_option("no_letter"), True)  # Other settings stay.
            for bad in ("nightly", True, None, ["beta"]):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    gui_profile.save_option("update_channel", bad)
            gui_profile.options_path().write_text('{"update_channel": "nightly", "no_letter": "yes"}',
                                                  encoding="utf-8")
            self.assertIsNone(gui_profile.read_option("update_channel"))
            self.assertIs(gui_profile.read_option("no_letter"), False)

    def test_real_tk_update_channel_menu_saves_choice_and_checks_that_channel(self):
        import tkinter as tk
        from tkinter import ttk
        import updater
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest("Tk display unavailable: " + type(error).__name__)
        root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)), \
                    patch.dict(os.environ, {"HH_APP_VERSION": "1.0.0-beta.1"}):
                app = gui.Application(root, tk, ttk, Mock())
                menu = app.update_menu
                labels = [menu.entrycget(index, "label") for index in range(menu.index("end") + 1)
                          if menu.type(index) != "separator"]
                self.assertEqual(labels, ["Стабильные версии", "Бета-версии", "Проверить обновления"])
                self.assertEqual(app.update_channel.get(), "beta")  # A beta install without a saved choice.
                calls, answers = [], {"stable": {"version": "1.0.0"}, "beta": None}

                def check(channel=None):
                    calls.append(channel)
                    if isinstance(answers[channel], Exception):
                        raise answers[channel]
                    return answers[channel]

                def run_now(work, done):
                    try:
                        done(work(), None)
                    except Exception as error:
                        done(None, error)
                app.run_in_background = run_now
                with patch.object(updater, "enabled", return_value=True), \
                        patch.object(updater, "check", side_effect=check):
                    menu.invoke(0)  # «Стабильные версии»
                    self.assertEqual(gui_profile.read_option("update_channel"), "stable")
                    self.assertEqual(calls, ["stable"])
                    self.assertEqual(app.update_release["version"], "1.0.0")
                    self.assertTrue(app.update_button.winfo_manager())
                    self.assertIn("1.0.0-beta.1 останется", app.status.get())
                    self.assertIn("Доступна версия 1.0.0", app.status.get())
                    menu.invoke(1)  # «Бета-версии»: the stable release found before no longer applies.
                    self.assertEqual(gui_profile.read_option("update_channel"), "beta")
                    self.assertEqual(calls, ["stable", "beta"])
                    self.assertIsNone(app.update_release)
                    self.assertFalse(app.update_button.winfo_manager())
                    self.assertIn("Обновлений нет", app.status.get())
                    answers["beta"] = updater.UpdateError("Не удалось связаться с GitHub.")
                    menu.invoke(3)  # «Проверить обновления»
                    self.assertEqual(calls[-1], "beta")
                    self.assertIn("Не удалось связаться с GitHub.", app.status.get())
                    self.assertIn("Канал обновлений: Бета-версии.", "\n".join(app.log_lines))
                with patch.object(updater, "enabled", return_value=False):
                    menu.invoke(3)
                    self.assertIn("только в установленной программе", app.status.get())
        finally:
            root.destroy()

    def test_real_tk_journal_window_file_and_infobar_link(self):
        import tkinter as tk
        from tkinter import ttk
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest("Tk display unavailable: " + type(error).__name__)
        root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
                app = gui.Application(root, tk, ttk, Mock())
                self.assertEqual(app.log_path, Path(temp) / ".local/state/hh-applicant-tool-gui/log/gui.log")
                app.append_log("Причина остановки: Stopped after HTTP 403")
                self.assertTrue(app.log_lines[-1].endswith("Причина остановки: Stopped after HTTP 403"))
                self.assertIn("Stopped after HTTP 403", app.log_path.read_text(encoding="utf-8"))
                app.say("Ошибка", "error")
                self.assertTrue(app.infobar_more.winfo_manager())  # «Подробнее» opens the journal.
                self.assertTrue(app.infobar_report.winfo_manager())  # «Копировать отчёт» sits beside it.
                app.stop_reason = "Stopped after HTTP 403"
                with patch.dict(os.environ, {"HH_APP_VERSION": "9.9.9"}):
                    app.infobar_report.invoke()
                copied = root.clipboard_get()
                self.assertIn("Версия: 9.9.9", copied)
                self.assertIn("Сообщение: Ошибка", copied)
                self.assertIn("Причина: Stopped after HTTP 403", copied)
                self.assertIn("Причина остановки: Stopped after HTTP 403", copied)
                self.assertNotIn(temp, copied)
                self.assertEqual(str(app.infobar_report["text"]), "Скопировано ✓")
                with patch("webbrowser.open") as browser:
                    app.report_issue()
                self.assertIn("Stopped+after+HTTP+403", browser.call_args.args[0])
                app.say("Готово", "info")
                self.assertFalse(app.infobar_more.winfo_manager())
                self.assertFalse(app.infobar_report.winfo_manager())
                app.infobar_more.invoke()
                view = app.log_view
                self.assertIn("Stopped after HTTP 403", view.get("1.0", "end"))
                app.append_log("Новая строка")
                self.assertIn("Новая строка", view.get("1.0", "end"))
                app.open_log()  # A second open reuses the window.
                self.assertIs(app.log_view, view)
                app.log_window.protocol("WM_DELETE_WINDOW")
                with patch.object(gui, "LOG_FILE_LIMIT", 10):
                    app.append_log("После ротации")
                self.assertTrue(app.log_path.with_name("gui.log.1").exists())
                self.assertIn("После ротации", app.log_path.read_text(encoding="utf-8"))
                self.assertNotIn("После ротации", app.log_path.with_name("gui.log.1").read_text(encoding="utf-8"))
        finally:
            root.destroy()

    def test_real_tk_auto_counter_counts_only_hh_accepted_responses(self):
        import tkinter as tk
        from tkinter import ttk
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest("Tk display unavailable: " + type(error).__name__)
        root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
                app = gui.Application(root, tk, ttk, Mock())
                session = gui_controller.Session("auto", {})
                app.session = session
                app.prepare_run_view("auto", 5)
                self.assertEqual(str(app.counter["text"]), "Успешных откликов: 0 из 5")
                for sending in (True, False):  # A finished send alone is not a success.
                    app.handle_frame(frame(session.run, "event", {"name": "sending", "data": sending}))
                self.assertEqual(str(app.counter["text"]), "Успешных откликов: 0 из 5")
                app.handle_frame(frame(session.run, "event", {"name": "counts", "data": {
                    "attempts": 4, "http_success": 2, "captcha_rejections": 1}}))
                self.assertEqual(str(app.counter["text"]),
                                 "Успешных откликов: 2 из 5 · отклонено капчей: 1 · без подтверждения HH: 1")
                for bad in ({"attempts": 1}, {"attempts": -1, "http_success": 0, "captcha_rejections": 0},
                            {"attempts": "1", "http_success": 0, "captcha_rejections": 0}, [1, 2, 3]):
                    with self.subTest(bad=bad), self.assertRaises(ProtocolError):
                        app.handle_frame(frame(session.run, "event", {"name": "counts", "data": bad}))
                app.prepare_run_view("apply", 1)
                app.handle_frame(frame(session.run, "event", {"name": "counts", "data": {
                    "attempts": 1, "http_success": 1, "captcha_rejections": 0}}))
                self.assertEqual(str(app.counter["text"]), "Отправлено: 1")
        finally:
            root.destroy()

    def test_real_tk_application_review_edits_the_letter_like_a_chat_answer(self):
        import tkinter as tk
        from tkinter import ttk
        from gui_protocol import LETTER_REVISION_FAILED
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest("Tk display unavailable: " + type(error).__name__)
        root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
                app = gui.Application(root, tk, ttk, Mock())
                session = gui_controller.Session("apply", {})
                app.session = session
                review = frame(session.run, "review", {"kind": "application", "context": "Vacancy",
                    "text": "Исходное письмо", "options": []})
                app.handle_frame(review)
                self.assertTrue(app.chat_frame.winfo_manager())  # The edit controls are shown.
                self.assertEqual(str(app.edit["state"]), "normal")
                self.assertIn("письмо", str(app.refine_label["text"]))
                self.assertEqual(str(app.letter["state"]), "normal")  # #17: fixed right in the field.
                self.assertIn("прямо в поле", str(app.decision_hint["text"]))
                self.assertFalse(hasattr(app, "manual"))  # No second box under the letter.
                self.assertFalse(app.option.winfo_manager())
                app.instruction.insert(0, "короче")
                app.refine()
                response = session.outgoing.get_nowait()
                self.assertEqual((response["id"], response["payload"]), (review["id"], {"action": "edit", "text": "короче"}))
                self.assertEqual(str(app.yes["state"]), "disabled")
                app.handle_frame(frame(session.run, "event", {"name": "letter_revision", "data": LETTER_REVISION_FAILED}))
                fresh = frame(session.run, "review", {"kind": "application", "context": "Vacancy",
                    "text": "Исходное письмо", "options": []})
                app.handle_frame(fresh)
                self.assertTrue(session.outgoing.empty())  # The edit did not also approve.
                self.assertIn(LETTER_REVISION_FAILED, app.status.get())
                app.letter.delete("1.0", "end")
                app.letter.insert("1.0", "Исправленное письмо")
                app.approve()
                response = session.outgoing.get_nowait()
                self.assertEqual((response["id"], response["payload"]),
                                 (fresh["id"], {"action": "manual", "text": "Исправленное письмо"}))
                # The worker shows the own letter once more: the GUI sends it without a second look.
                again = frame(session.run, "review", {"kind": "application", "context": "Vacancy",
                    "text": "Исправленное письмо", "options": []})
                app.handle_frame(again)
                response = session.outgoing.get_nowait()
                self.assertEqual((response["id"], response["payload"]), (again["id"], {"action": "yes", "text": ""}))
                self.assertIsNone(session.state.pending)
                self.assertEqual(str(app.yes["state"]), "disabled")
                self.assertEqual(app.letter.get("1.0", "end-1c"), "Исправленное письмо")
                chat = frame(session.run, "review", {"kind": "chat", "context": "Question",
                    "text": "Ответ", "options": []})
                app.handle_frame(chat)
                self.assertTrue(session.outgoing.empty())  # Only the review right after the own text.
                self.assertEqual(app.letter.get("1.0", "end-1c"), "Ответ")
                self.assertEqual(str(app.letter["state"]), "normal")
                self.assertIn("ответ", str(app.refine_label["text"]))
        finally:
            root.destroy()

    def test_real_tk_field_edit_answers_only_the_identical_next_review(self):
        import tkinter as tk
        from tkinter import ttk
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest("Tk display unavailable: " + type(error).__name__)
        root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
                app = gui.Application(root, tk, ttk, Mock())
                session = gui_controller.Session("apply", {})
                app.session = session
                app.prepare_run_view("apply", 1)

                def show(text, context="Vacancy", kind="application", options=()):
                    review = frame(session.run, "review", {"kind": kind, "context": context,
                                                            "text": text, "options": list(options)})
                    app.handle_frame(review)
                    return review

                def answer():
                    response = session.outgoing.get_nowait()
                    return response["id"], response["payload"]

                show("Первое письмо")
                app.respond("no")
                answer()
                second = show("Второе письмо")
                # Layout-independent keys of the field (#17): undo cannot bring back the previous
                # letter, paste adds to the text. A hidden window gets no key events.
                press = lambda code: app.letter.clipboard_keys(SimpleNamespace(keycode=code))
                press(90)
                self.assertEqual(app.letter.get("1.0", "end-1c"), "Второе письмо")
                root.clipboard_clear()
                root.clipboard_append(" и ещё")
                app.letter.mark_set("insert", "end-1c")
                press(86)
                self.assertEqual(app.letter.get("1.0", "end-1c"), "Второе письмо и ещё")
                # An emptied field is not sent: the review stays open.
                app.letter.delete("1.0", "end")
                app.approve()
                self.assertTrue(session.outgoing.empty())
                self.assertEqual(session.state.pending["id"], second["id"])
                self.assertIn("Поле пустое", app.status.get())
                # Own text + a request to AI: the own text goes first, the request follows on its echo.
                app.letter.insert("1.0", "Моё письмо")
                app.instruction.insert(0, "короче")
                app.refine()
                self.assertEqual(answer(), (second["id"], {"action": "manual", "text": "Моё письмо"}))
                echo = show("Моё письмо")
                self.assertEqual(answer(), (echo["id"], {"action": "edit", "text": "короче"}))
                # The echo must match exactly: another vacancy with the same text is shown, not sent.
                revised = show("Короткое письмо")
                self.assertTrue(session.outgoing.empty())
                app.letter.insert("end", "!")
                app.approve()
                self.assertEqual(answer(), (revised["id"], {"action": "manual", "text": "Короткое письмо!"}))
                other = show("Короткое письмо!", context="Another vacancy")
                self.assertTrue(session.outgoing.empty())
                self.assertEqual(session.state.pending["id"], other["id"])
                self.assertEqual(str(app.yes["state"]), "normal")
                app.letter.insert("end", "!")
                app.respond("no")
                answer()
                app.letter.insert("end", "x")
                self.assertEqual(app.letter.get("1.0", "end-1c"), "Короткое письмо!!")  # Locked after the answer.

                # A chat with buttons: the field stays read-only, the list picks the answer.
                chat = show("Да", context="Question", kind="chat", options=("Да", " Нет "))
                self.assertEqual(str(app.letter["state"]), "disabled")
                self.assertTrue(app.option.winfo_manager())
                self.assertTrue(app.option_label.winfo_manager())
                self.assertEqual(app.option.current(), 0)  # The proposed answer is preselected.
                app.approve()
                self.assertEqual(answer(), (chat["id"], {"action": "yes", "text": ""}))
                chat = show("Да", context="Question", kind="chat", options=("Да", " Нет "))
                app.option.current(1)
                app.select_option()
                self.assertEqual(app.letter.get("1.0", "end-1c"), " Нет ")
                app.approve()
                self.assertEqual(answer(), (chat["id"], {"action": "manual", "text": " Нет "}))
                echo = show(" Нет ", context="Question", kind="chat", options=("Да", " Нет "))
                self.assertEqual(answer(), (echo["id"], {"action": "yes", "text": ""}))
                self.assertIsNone(session.state.pending)
        finally:
            root.destroy()

    def test_real_tk_field_edit_drives_send_button_hint_and_revert(self):
        import tkinter as tk
        from tkinter import ttk
        from gui_protocol import TEXT_LIMIT
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest("Tk display unavailable: " + type(error).__name__)
        root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
                app = gui.Application(root, tk, ttk, Mock())
                session = gui_controller.Session("chats", {})
                app.session = session
                app.prepare_run_view("chats", 1)

                def show(text, options=()):
                    review = frame(session.run, "review", {"kind": "chat", "context": "Question",
                                                            "text": text, "options": list(options)})
                    app.handle_frame(review)
                    return review

                def answer():
                    response = session.outgoing.get_nowait()
                    return response["id"], response["payload"]

                def retype(text):
                    app.letter.delete("1.0", "end")
                    app.letter.insert("1.0", text)
                    root.update()  # Tk delivers <<Modified>> from its event queue.

                review = show("Ответ")
                self.assertEqual(str(app.decision_hint["text"]),
                                 "Текст можно поправить прямо в поле, уйдёт то, что в нём.")
                self.assertFalse(app.revert.winfo_manager())
                app.letter.insert("end", "!")
                root.update()
                self.assertEqual(str(app.decision_hint["text"]), "Текст изменён, уйдёт в таком виде.")
                self.assertTrue(app.revert.winfo_manager())
                self.assertEqual(str(app.yes["state"]), "normal")
                # Every later keystroke is followed too, not only the first change.
                app.letter.insert("end", "!")
                root.update()
                self.assertTrue(app.revert.winfo_manager())
                # An empty field cannot be sent: the button is off and the hint says why.
                retype("  \n")
                self.assertEqual(str(app.yes["state"]), "disabled")
                self.assertIn("Поле пустое", str(app.decision_hint["text"]))
                app.approve()
                self.assertTrue(session.outgoing.empty())
                # Over the protocol limit: off as well, so the worker never gets an invalid decision.
                retype("я" * (TEXT_LIMIT + 1))
                self.assertEqual(str(app.yes["state"]), "disabled")
                self.assertIn(str(TEXT_LIMIT + 1), str(app.decision_hint["text"]))
                self.assertFalse(app.answer_with_field("yes"))
                self.assertTrue(session.outgoing.empty())
                retype("я" * TEXT_LIMIT)
                self.assertEqual(str(app.yes["state"]), "normal")
                # «Вернуть исходный» puts the reviewed text back and sends a plain «yes».
                app.revert.invoke()
                self.assertEqual(app.letter.get("1.0", "end-1c"), "Ответ")
                root.update()
                self.assertEqual(str(app.decision_hint["text"]),
                                 "Текст можно поправить прямо в поле, уйдёт то, что в нём.")
                self.assertFalse(app.revert.winfo_manager())
                self.assertEqual(str(app.yes["state"]), "normal")
                app.approve()
                self.assertEqual(answer(), (review["id"], {"action": "yes", "text": ""}))
                self.assertFalse(app.revert.winfo_manager())
                # Following every keystroke must not lose the edit: «Отправить» sends the field verbatim.
                review = show("Ответ")
                app.letter.insert("end", " правка")
                root.update()
                app.letter.insert("end", "!")
                root.update()
                self.assertEqual(str(app.decision_hint["text"]), "Текст изменён, уйдёт в таком виде.")
                app.approve()
                self.assertEqual(answer(), (review["id"], {"action": "manual", "text": "Ответ правка!"}))
                review = show("Ответ правка!")
                self.assertEqual(answer(), (review["id"], {"action": "yes", "text": ""}))
                # «Переписать» after several keystrokes hands AI the edited text, then the request.
                review = show("Ответ")
                app.letter.insert("end", " а")
                root.update()
                app.letter.insert("end", "б")
                root.update()
                app.instruction.insert(0, "Короче")
                app.refine()
                self.assertEqual(answer(), (review["id"], {"action": "manual", "text": "Ответ аб"}))
                review = show("Ответ аб")
                self.assertEqual(answer(), (review["id"], {"action": "edit", "text": "Короче"}))
                app.instruction.delete(0, "end")
                # «Пропустить» after an edit is a plain «no».
                review = show("Ответ")
                app.letter.insert("end", "!")
                root.update()
                app.letter.insert("end", "!")
                root.update()
                app.no.invoke()
                self.assertEqual(answer(), (review["id"], {"action": "no", "text": ""}))
                # A request to AI over the limit is not sent either.
                review = show("Ответ")
                app.instruction.insert(0, "я" * (TEXT_LIMIT + 1))
                app.refine()
                self.assertTrue(session.outgoing.empty())
                self.assertIn("слишком длинная", app.status.get())
                # A chat with buttons stays read-only: no revert, no edit hint.
                app.respond("no")
                answer()
                show("Да", options=("Да", "Нет"))
                self.assertEqual(str(app.letter["state"]), "disabled")
                self.assertEqual(str(app.decision_hint["text"]), "Уйдёт вариант из поля выше.")
                app.option.current(1)
                app.select_option()
                root.update()
                self.assertFalse(app.revert.winfo_manager())
                self.assertEqual(str(app.decision_hint["text"]), "Уйдёт вариант из поля выше.")
        finally:
            root.destroy()


class RoundedImageChecks(unittest.TestCase):
    def test_rounded_rows_keep_surface_corners_fill_and_outline(self):
        rows = [row.strip("{}").split() for row in gui.rounded_rows(6, "#000000", "#efff55", "#ffffff", 1)
                .split("} {")]
        side = 14 + gui.ROUNDED_MIDDLE
        self.assertEqual((len(rows), {len(row) for row in rows}), (side, {side}))
        self.assertEqual(rows[0][0], "#000000")  # The corner shows the surface under the card.
        self.assertEqual(rows[side // 2][side // 2], "#efff55")  # The middle stretches with the fill colour.
        self.assertEqual(rows[7][0], "#ffffff")  # The straight edge carries the outline.
        plain = [row.strip("{}").split() for row in gui.rounded_rows(6, "#000000", "#141414").split("} {")]
        self.assertEqual((plain[0][0], plain[-1][-1], plain[7][0]), ("#000000", "#000000", "#141414"))
        self.assertNotIn("#ffffff", {pixel for row in plain for pixel in row})


class AttentionChecks(unittest.TestCase):
    def test_alert_rule_covers_errors_and_long_runs_only(self):
        for action in ("resumes", "models", "hh_login", "auto", "apply", "chats", "preview"):
            with self.subTest(action=action):
                self.assertTrue(gui.needs_attention("error", action))
                self.assertTrue(gui.needs_attention("warning", action))
                self.assertFalse(gui.needs_attention("info", action))  # user pressed stop
        for action in ("auto", "apply", "chats", "preview"):
            self.assertTrue(gui.needs_attention("success", action))
        for action in ("resumes", "models", "hh_login", "chatgpt_login"):
            self.assertFalse(gui.needs_attention("success", action))

    def test_alert_picks_sound_by_severity_and_never_raises(self):
        import winsound
        window = Mock()
        window.winfo_id.side_effect = RuntimeError("no window")
        with patch("winsound.MessageBeep") as beep:
            for level, sound in (("error", winsound.MB_ICONHAND),
                                 ("warning", winsound.MB_ICONEXCLAMATION),
                                 ("success", winsound.MB_ICONASTERISK)):
                gui.attention(window, level)
                self.assertEqual(beep.call_args.args, (sound,))
            beep.side_effect = RuntimeError("no sound device")
            gui.attention(window, "error")

    def test_captcha_event_alerts_and_explains(self):
        session = SimpleNamespace(run="RUN", cancelled=threading.Event())
        app = SimpleNamespace(append_log=Mock(), say=Mock(), root=Mock(), session=session)
        frame = {"run": "RUN", "type": "event", "payload": {"name": "captcha", "data": True}}
        with patch("gui.attention") as alert:
            try:
                gui.Application.handle_frame(app, frame)
            except (AttributeError, KeyError, TypeError) as error:
                self.fail(f"captcha event needs more GUI state than expected: {error!r}")
        alert.assert_called_once_with(app.root, "warning")
        self.assertIn("Капча", app.append_log.call_args.args[0])
        self.assertEqual(app.say.call_args.args[1], "warning")

    def test_finish_run_alerts_through_the_rule(self):
        app = SimpleNamespace(
            close_device_window=Mock(), stop_chat_wait=Mock(), finish_message=Mock(return_value="msg"),
            append_log=Mock(), set_busy=Mock(), say=Mock(), next_hint=Mock(return_value=""),
            finish_severity=Mock(return_value="error"), root=Mock(), show_tab=Mock(), finish_action=Mock(return_value=None),
            work=Mock(winfo_ismapped=Mock(return_value=False)))
        session = SimpleNamespace(action="auto")
        with patch("gui.attention") as alert:
            gui.Application.finish_run(app, session, {"success": False})
            alert.assert_called_once_with(app.root, "error")
            app.show_tab.assert_not_called()  # #11: a failure does not swap the view for the journal.
            app.finish_severity.return_value = "info"
            gui.Application.finish_run(app, session, {"success": False})
            alert.assert_called_once()


class StepChecks(unittest.TestCase):
    def test_new_user_sees_one_current_step_and_locked_actions_explain_why(self):
        from gui_steps import CURRENT, DONE, LOCKED, Progress, blocker, next_hint, step_states
        fresh = Progress()
        self.assertEqual(step_states(fresh), [CURRENT, LOCKED, LOCKED, LOCKED])
        self.assertIn("Войти в HH", next_hint(fresh))
        self.assertIsNone(blocker("hh_login", fresh))
        self.assertIn("войди в HH", blocker("resumes", fresh))
        self.assertIn("войди в HH", blocker("preview", fresh))
        hh_only = Progress(hh=True)
        self.assertEqual(step_states(hh_only), [CURRENT, "open", LOCKED, LOCKED])
        self.assertIn("«AI-провайдер…»", blocker("models", hh_only))  # #5: the menu, not a step.
        ready = Progress(hh=True, chatgpt=True, resume=True, search=True, model=True)
        self.assertEqual(step_states(ready), [DONE, DONE, DONE, CURRENT])
        for action in ("preview", "apply", "auto", "chats", "resumes", "models"):
            self.assertIsNone(blocker(action, ready))
        no_search = Progress(hh=True, chatgpt=True, resume=True, model=True)
        self.assertIn("поисковый запрос", blocker("apply", no_search))
        self.assertIsNone(blocker("chats", no_search))

    def test_auto_fields_are_validated_in_plain_language(self):
        from auto_send import validate_settings
        from gui_steps import parse_auto_settings
        values, problem = parse_auto_settings("3", "60", "90,5")
        self.assertIsNone(problem)
        validate_settings(*values)
        for fields in (("x", "60", "180"), ("0", "60", "180"), ("1", "0", "1"), ("1", "200", "100"), ("1", "a", "1")):
            values, problem = parse_auto_settings(*fields)
            self.assertIsNone(values)
            self.assertTrue(problem)

    def test_login_state_reads_only_key_presence_from_disposable_profile(self):
        from gui_steps import hh_signed_in
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
            self.assertFalse(hh_signed_in())
            path = gui_profile.profile_dir() / "token.json"
            path.parent.mkdir(parents=True)
            path.write_text("{broken", encoding="utf-8")
            self.assertFalse(hh_signed_in())
            path.write_text(json.dumps({"token": {"refresh_token": "offline"}}), encoding="utf-8")
            self.assertTrue(hh_signed_in())

    def test_failure_message_names_the_action_and_hides_unknown_send_warning_for_logins(self):
        app = gui.Application.__new__(gui.Application)
        app.sending = False
        data = {"done": None, "success": False, "cancelled": False, "forced": False}
        self.assertIn("Вход в HH не выполнен", app.finish_message(data, "hh_login"))
        self.assertNotIn("неизвестен", app.finish_message(data, "hh_login"))
        self.assertIn("неизвестен", app.finish_message(data, "apply"))

    def test_preview_shows_a_ready_letter_and_says_when_there_is_none(self):
        app = gui.Application.__new__(gui.Application)
        app.sending, app.session = False, None
        app.previews = [{"vacancy": {"name": "Senior"}, "reason": "Senior", "text": "Пропущена: Senior"},
                        {"vacancy": {"name": "DevOps"}, "text": "Письмо"},
                        {"vacancy": {"name": "Lead"}, "reason": "Lead", "text": "Пропущена: Lead"}]
        app.preview_box, app.context, app.letter = Mock(), Mock(), Mock()
        app.preview_box.current.side_effect = lambda index=None: 1 if index is None else None
        app.replace_text = Mock()
        app.show_first_letter()
        app.preview_box.current.assert_any_call(1)
        app.replace_text.assert_called_with(app.letter, "Письмо")
        data = {"done": None, "success": True, "cancelled": False, "forced": False}
        self.assertIn("Письма — в списке", app.finish_message(data, "preview"))
        app.previews = [app.previews[0], app.previews[2]]
        app.replace_text.reset_mock()
        app.show_first_letter()
        app.replace_text.assert_not_called()  # Only skipped vacancies: nothing to show as a letter.
        self.assertIn("писем нет: все найденные вакансии пропущены", app.finish_message(data, "preview"))

    def test_own_stop_reason_replaces_the_login_hint(self):
        app = gui.Application.__new__(gui.Application)
        app.sending = False
        app.stop_reason = "Stopped: 3 letters in a row failed the letter check; check the cover letter prompt"
        data = {"done": None, "success": False, "cancelled": False, "forced": False}
        message = app.finish_message(data, "auto")
        self.assertIn("Запуск остановлен. Писем подряд не прошли проверку: 3.", message)
        self.assertNotIn("Stopped", message)  # #11: the internal English text stays in the journal.
        self.assertNotIn("Проверь вход в HH", message)

    def test_known_stop_reasons_read_as_russian_sentences(self):
        import re
        import time
        from gui_steps import readable_reason
        reset = int(time.time()) + 3600
        cases = {
            f"Stopped: openrouter.ai: daily limit of free model requests reached (HTTP 429); reset_epoch={reset}; "
            "wait for the daily reset, add credits or choose another provider; no automatic replay":
                "Закончился дневной лимит бесплатных запросов openrouter.ai. Он обновится "
                + time.strftime("в %H:%M" if time.localtime(reset).tm_yday == time.localtime().tm_yday
                                else "%d.%m в %H:%M", time.localtime(reset)),
            f"Stopped: fallback list exhausted: every model failed or rests; reset_epoch={reset}; wait":
                "Модели из списка запасных закончились",
            "Preview stopped after model failure: api.groq.com: rate limit (HTTP 429); wait a minute and retry":
                "AI-провайдер api.groq.com ограничил частоту запросов",
            "Stopped: openrouter.ai: HTTP 401; check the API key and model access; no automatic replay":
                "отклонил запрос (HTTP 401)",
            "Stopped: openrouter.ai: HTTP 500; no automatic replay": "вернул ошибку HTTP 500",
            "Stopped: model generation failed; check ChatMock logs; no automatic replay; no application sent":
                "Модель не написала письмо",
            "Preview stopped: empty model response": "пустой ответ",
            "Preview stopped after HTTP 429": "HH ограничил частоту запросов",
            "Stopped after HTTP 403": "Проверь вход в HH",
            "Stopped after HTTP 404 for GET https://api.hh.ru/resumes/mine": "HH вернул ошибку HTTP 404",
            "HH не нашёл 3 вакансии подряд (HTTP 404). Запуск остановлен.": "HH не нашёл 3 вакансии подряд",
            "HH web session is not logged in (HTTP 403 for GET https://hh.ru/applicant/my_resumes); "
            "log in to HH again (GUI: Settings > HH account; CLI: windows/hh-authorize.ps1), then retry":
                "Вход в HH на сайте истёк",
            "Send outcome uncertain; connection failed; check HH manually before any retry": "Неизвестно, дошёл ли отклик",
            "Send returned HTTP 409; json_errors=x; check HH manually before any retry": "HH не принял отклик (HTTP 409)",
            "Manual HH captcha failed or cancelled; check HH before retrying": "Капча не введена",
            "Preview stopped after a network failure; no automatic retry": "Нет связи с HH",
            "HH повторно запросил капчу на 2 вакансиях подряд. Запуск остановлен.": "HH повторно запросил капчу",
            "Письмо упоминает уровень джун/миддл для вакансии без Senior/Lead": "Письмо упоминает уровень",
            "Some brand new internal guard text": "Запуск остановлен защитой программы.",
        }
        for reason, expected in cases.items():
            with self.subTest(reason=reason):
                text = readable_reason(reason)
                self.assertIn(expected, text)
                self.assertIsNone(re.search(r"\b(?:Stopped|stopped|check|retry|failed)\b", text))
        self.assertIn("обновится завтра", readable_reason(
            "Stopped: openrouter.ai: daily limit of free model requests reached (HTTP 429); wait"))

    def test_error_report_names_version_error_and_hides_private_text(self):
        from gui_steps import ISSUE_URL_LIMIT, ISSUES_URL, REPORT_LINES, error_report, issue_url
        home = r"C:\Users\Иван"
        lines = [f"10:00:{n:02d}  строка {n}" for n in range(REPORT_LINES + 5)] + [
            "15:59:25  Отклонённое письмо: Привет, мой телеграм @ivan",
            r"15:59:25  ChatMock diagnostic log preserved: c:\users\иван\.local\state\run\x.log",
            "15:59:26  Path C:/Users/Иван/.local/state",
            "16:07:52  Причина остановки: Stopped after HTTP 404 for GET https://api.hh.ru/vacancies/1",
        ]
        report = error_report(lines, version="0.6.2-beta.1", system="Windows 11",
                              status="Запуск остановлен. HH вернул ошибку HTTP 404.",
                              reason="Stopped after HTTP 404 for GET https://api.hh.ru/vacancies/1", home=home)
        self.assertIn("Версия: 0.6.2-beta.1", report)
        self.assertIn("Система: Windows 11", report)
        self.assertIn("Сообщение: Запуск остановлен. HH вернул ошибку HTTP 404.", report)
        self.assertIn("Причина: Stopped after HTTP 404 for GET https://api.hh.ru/vacancies/1", report)
        self.assertIn("Отклонённое письмо: [скрыто]", report)
        self.assertNotIn("@ivan", report)
        self.assertNotIn("Иван", report)
        self.assertNotIn("иван", report)
        self.assertIn(r"~\.local\state\run\x.log", report)
        self.assertIn("~/.local/state", report)
        self.assertNotIn("строка 0\n", report)  # Only the journal tail goes in.
        self.assertEqual(report.count("\n10:00:"), REPORT_LINES - 4)
        self.assertIn("Версия: из исходников", error_report([], home=None))
        url = issue_url(report)
        self.assertTrue(url.startswith(ISSUES_URL + "?"))
        body = parse_qs(urlsplit(url).query)["body"][0]
        self.assertIn(report, body)
        long_url = issue_url("x" * ISSUE_URL_LIMIT)
        self.assertLessEqual(len(long_url), ISSUE_URL_LIMIT)
        self.assertIn("Ctrl+V", parse_qs(urlsplit(long_url).query)["body"][0])

    def test_rejected_letter_is_logged_with_vacancy_and_text(self):
        from gui_protocol import LETTER_LEVEL_REJECTED
        app = gui.Application.__new__(gui.Application)
        app.session = SimpleNamespace(run="r", cancelled=threading.Event())
        app.append_log = Mock()

        def event(data):
            app.handle_frame({"run": "r", "type": "event",
                              "payload": {"name": "letter_rejected", "data": data}})
        event({"vacancy": {"name": "DevOps", "employer": {"name": "Example"}},
               "reason": LETTER_LEVEL_REJECTED, "text": "Готов на миддл."})
        logged = [call.args[0] for call in app.append_log.call_args_list]
        self.assertIn("Вакансия пропущена", logged[0])
        self.assertEqual(logged[1:], ["Вакансия: DevOps — Example", "Отклонённое письмо: Готов на миддл."])
        app.append_log.reset_mock()
        event({"vacancy": {"name": "DevOps"}, "reason": "free text", "text": "x"})
        app.append_log.assert_not_called()

    def test_chat_wait_countdown_survives_float_overshoot(self):
        app = gui.Application.__new__(gui.Application)
        app.session = SimpleNamespace(run="r", cancelled=threading.Event())
        app.root = Mock(after=Mock(return_value="job-1"))
        app.say = Mock()
        # For this monotonic value (t + 60) - t is slightly above 60.
        with patch("time.monotonic", return_value=4070.309673198955):
            app.start_chat_wait(60)
        self.assertIn("осталось 60 с", app.say.call_args.args[0])

    def test_chat_follow_up_wait_shows_countdown_and_its_end(self):
        app = gui.Application.__new__(gui.Application)
        app.session = SimpleNamespace(run="r", cancelled=threading.Event())
        app.root = Mock(after=Mock(return_value="job-1"))
        app.append_log, app.say = Mock(), Mock()

        def event(name, data):
            app.handle_frame({"run": "r", "type": "event", "payload": {"name": name, "data": data}})
        event("chat_wait", 60)
        app.append_log.assert_called_with("Жду следующий вопрос робота в этом чате (до 60 с).")
        self.assertIn("осталось 60 с", app.say.call_args.args[0])
        app.root.after.assert_called_once_with(1000, app.tick_chat_wait)
        event("chat_wait_end", "timeout")
        app.root.after_cancel.assert_called_once_with("job-1")
        self.assertIsNone(app.chat_wait_until)
        app.append_log.assert_called_with(gui.CHAT_WAIT_ENDS["timeout"])
        app.say.assert_called_with(gui.CHAT_WAIT_ENDS["timeout"])
        app.tick_chat_wait()  # A late tick after the end must not restart the countdown.
        app.root.after.assert_called_once()
        for bad in (0, 3601, "60", True):
            event("chat_wait", bad)
        event("chat_wait_end", "unknown")
        app.root.after.assert_called_once()

    def test_network_failure_message_names_the_host_instead_of_the_action_hint(self):
        app = gui.Application.__new__(gui.Application)
        app.sending = False
        done = {"success": False, "cancelled": False, "unknown": False, "network": "auth.openai.com",
                "counts": {"attempts": 0, "http_success": 0, "captcha_rejections": 0}}
        message = app.finish_message({"done": done, "success": False, "cancelled": False,
                                      "forced": False}, "chatgpt_login")
        self.assertIn("Нет связи с сервером auth.openai.com", message)
        self.assertNotIn("Введи код", message)

    def test_real_tk_first_run_locks_later_steps_and_shows_login_input_in_step_one(self):
        import tkinter as tk
        from tkinter import ttk
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest("Tk display unavailable: " + type(error).__name__)
        root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
                app = gui.Application(root, tk, ttk, Mock())
                root.update_idletasks()
                # #5: a new profile opens only the setup wizard, on its first step.
                self.assertEqual(app.wizard.winfo_manager(), "pack")
                self.assertEqual(app.body.winfo_manager(), "")
                self.assertEqual(app.wizard_page, "hh")
                self.assertEqual(str(app.wizard_step["text"]), "Настройка · Шаг 1 из 3")
                self.assertEqual(str(app.wizard_next["state"]), "disabled")  # «Далее» waits for the login.
                self.assertEqual(app.wizard_close.winfo_manager(), "")  # No way around the first setup.
                self.assertEqual(str(app.action_buttons["hh_login"]["state"]), "normal")
                self.assertEqual(str(app.action_buttons["hh_login"]["style"]), "Accent.TButton")
                for action in ("resumes", "models", "preview", "apply", "auto", "chats"):
                    self.assertEqual(str(app.action_buttons[action]["state"]), "disabled", action)
                self.assertIn("Войти в HH", app.status.get())
                self.assertFalse(app.decision.winfo_manager())  # No disabled send button on first run.
                self.assertFalse(hasattr(app, "tabs"))  # #11: no journal tab in the work view.
                app.session = gui_controller.Session("hh_login", {})
                app.handle_frame(frame(app.session.run, "review", {"kind": "credential",
                    "context": "Email или телефон от аккаунта HH", "text": "", "options": []}))
                self.assertEqual(app.credential_frame.winfo_manager(), "grid")
                self.assertEqual(str(app.credential["show"]), "")  # The person sees what they type.
                self.assertEqual(app.credential_label["text"], "Email или телефон от аккаунта HH")
                app.credential.insert(0, "test@example.invalid")
                app.submit_credential()
                self.assertEqual(app.session.outgoing.get_nowait()["payload"],
                                 {"action": "submit", "text": "test@example.invalid"})
        finally:
            root.destroy()


class WizardChecks(unittest.TestCase):
    """#5: first-run wizard, the Settings menu and warnings for a lost login."""

    def run_app(self, test, *, prepare=lambda: None, patches=()):
        import contextlib
        import tkinter as tk
        from tkinter import ttk
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest("Tk display unavailable: " + type(error).__name__)
        root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)), \
                 contextlib.ExitStack() as stack:
                # A signed-in profile would load resumes through a real worker: never in these tests.
                stack.enter_context(patch.object(gui.Application, "auto_load_resumes", lambda _self: None))
                stack.enter_context(patch.object(gui.Application, "check_updates", lambda _self: None))
                for item in patches:
                    stack.enter_context(item)
                prepare()
                app = gui.Application(root, tk, ttk, Mock())
                root.update()
                test(app, root)
        finally:
            root.destroy()

    @staticmethod
    def sign_in_hh():
        path = gui_profile.profile_dir() / "token.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"token": {"refresh_token": "offline"}}), encoding="utf-8")

    def complete_profile(self, provider="http://127.0.0.1:11434/v1"):
        self.sign_in_hh()
        gui_profile.set_provider(provider)
        gui_profile.set_model("qwen")
        gui_profile.save_search("r", "Python")

    def test_next_waits_for_each_step_and_back_keeps_what_was_entered(self):
        def test(app, _root):
            self.assertEqual(app.wizard_page, "hh")
            app.signed_hh = True
            app.refresh_steps()
            self.assertEqual(str(app.wizard_next["state"]), "normal")
            app.wizard_next.invoke()
            self.assertEqual(app.wizard_page, "ai")
            self.assertEqual(str(app.wizard_next["state"]), "disabled")  # No model checked yet.
            app.wizard_move(1)
            self.assertEqual(app.wizard_page, "ai")  # «Далее» cannot be forced past the step.
            app.session = gui_controller.Session("models", {})
            # «Проверить подключение» picks the model by itself: there is no list to choose from.
            app.handle_frame(frame(app.session.run, "event", {"name": "models", "data": ["qwen", "llama"]}))
            app.session = None
            self.assertEqual(app.model.get(), "qwen")
            self.assertIn("qwen (выбрана автоматически)", str(app.model_state["text"]))
            app.refresh_steps()
            app.wizard_next.invoke()
            self.assertEqual((app.wizard_page, str(app.wizard_step["text"])), ("resume", "Настройка · Шаг 3 из 3"))
            app.search.set("Python разработчик")
            app.wizard_back.invoke()
            app.wizard_next.invoke()
            self.assertEqual(app.wizard_search_entry.get(), "Python разработчик")  # «Назад» keeps the input.
            self.assertEqual(app.search_entry.get(), "Python разработчик")  # One variable for both screens.
            app.resumes = [{"id": "r", "title": "Python"}]
            for box in (app.resume_box, app.resume_box_main):
                box.configure(values=["Python"])
            app.resume_box.current(0)
            app.refresh_steps()
            app.wizard_next.invoke()
            self.assertEqual(app.wizard_page, "done")
            self.assertFalse(app.wizard_next.winfo_manager())
            self.assertIs(gui_profile.read_option("setup_done"), False)
            app.finish_wizard()
            self.assertEqual(app.body.winfo_manager(), "pack")
            self.assertEqual(app.wizard.winfo_manager(), "")
            self.assertIs(gui_profile.read_option("setup_done"), True)
        self.run_app(test, prepare=lambda: gui_profile.set_provider("http://127.0.0.1:11434/v1"))

    def test_ai_step_for_each_provider_and_the_no_letter_shortcut(self):
        cases = (("http://127.0.0.1:8000/v1", "gpt-5", "ChatGPT ✓ · gpt-5"),
                 ("https://openrouter.ai/api/v1", None, "бесплатные модели ✓"),
                 ("http://127.0.0.1:11434/v1", "qwen", "локальная модель ✓ · qwen"))
        for base_url, model, label in cases:
            with self.subTest(provider=base_url):
                def prepare(base_url=base_url, model=model):
                    gui_profile.set_provider(base_url)
                    if model:
                        gui_profile.set_model(model)

                def test(app, _root, label=label):
                    self.assertIs(app.page_done("ai"), True)  # The free mode needs no model at all.
                    self.assertIn(label, str(app.setup_status["text"]))
                self.run_app(test, prepare=prepare,
                             patches=(patch("ai_provider.read_key", return_value="sk-test"),
                                      patch("gui_steps.chatgpt_signed_in", return_value=True)))
        def chatmock_without_login(app, _root):
            self.assertIs(app.page_done("ai"), False)
            app.no_letter.set(True)  # Applications without a letter need no AI (#9).
            self.assertIs(app.page_done("ai"), True)
            self.assertEqual(app.wizard_sequence(), ["hh", "ai", "resume", "done"])
            self.assertEqual(str(app.wizard_step["text"]), "Настройка · Шаг 1 из 3")
        self.run_app(chatmock_without_login, patches=(patch("gui_steps.chatgpt_signed_in", return_value=False),))

    def test_a_profile_set_up_before_the_wizard_opens_the_main_screen(self):
        def test(app, root):
            self.assertEqual(app.wizard.winfo_manager(), "")
            self.assertEqual(app.body.winfo_manager(), "pack")
            self.assertIs(gui_profile.read_option("setup_done"), True)
            self.assertEqual(str(app.setup_status["text"]), "HH ✓ · локальная модель ✓ · qwen")
        self.run_app(test, prepare=self.complete_profile)

    def test_lost_login_warns_with_one_button_instead_of_the_wizard(self):
        def prepare():
            self.complete_profile()
            gui_profile.save_option("setup_done", True)
            (gui_profile.profile_dir() / "token.json").unlink()  # The HH login is gone.
        def test(app, root):
            root.update()
            self.assertEqual(app.wizard.winfo_manager(), "")
            self.assertIn("Вход в HH не выполнен или истёк", app.status.get())
            self.assertEqual(str(app.infobar_action["text"]), "Войти")
            self.assertTrue(app.infobar_action.winfo_manager())
            app.infobar_action.invoke()
            self.assertEqual((app.wizard_page, app.wizard_settings), ("hh", True))
            self.assertEqual(app.wizard_close.winfo_manager(), "pack")  # Settings can be left at once.
            app.wizard_close.invoke()
            self.assertEqual(app.body.winfo_manager(), "pack")
            self.assertFalse(app.infobar_action.winfo_manager())
        self.run_app(test, prepare=prepare)

        def key_prepare():
            self.complete_profile("https://openrouter.ai/api/v1")
            gui_profile.save_option("setup_done", True)
        def key_test(app, root):
            root.update()
            self.assertIn("Ключ AI-провайдера не найден", app.status.get())
            self.assertEqual(str(app.infobar_action["text"]), "Изменить ключ")
        self.run_app(key_test, prepare=key_prepare, patches=(patch("ai_provider.read_key", return_value=None),))

    def test_settings_menu_opens_setup_pages_and_locks_during_a_run(self):
        def test(app, _root):
            menu = app.settings_menu
            labels = [menu.entrycget(index, "label") for index in range(menu.index("end") + 1)
                      if menu.type(index) == "command"]
            self.assertEqual(labels, ["Аккаунт HH…", "AI-провайдер…", "Стили письма…", "Фильтры вакансий…",
                                      "Журнал…", "Пройти настройку заново"])
            menu.invoke("AI-провайдер…")
            self.assertEqual((app.wizard_page, app.wizard_settings), ("ai", True))
            app.wizard_next.invoke()
            self.assertEqual(app.wizard_page, "resume")
            app.close_wizard()
            menu.invoke("Журнал…")
            self.assertIsNotNone(app.log_view)
            app.set_busy(True)
            self.assertEqual(menu.entrycget("Аккаунт HH…", "state"), "disabled")
            self.assertEqual(menu.entrycget("Фильтры вакансий…", "state"), "disabled")
            self.assertEqual(menu.entrycget("Журнал…", "state"), "normal")
            app.set_busy(False)
            self.assertEqual(menu.entrycget("Аккаунт HH…", "state"), "normal")
            menu.invoke("Пройти настройку заново")
            self.assertEqual((app.wizard_page, app.wizard_settings), ("hh", False))
            self.assertEqual(app.wizard_close.winfo_manager(), "")
        self.run_app(test, prepare=self.complete_profile)

    def filters_file(self):
        return gui_profile.filters_path()

    def test_filters_window_saves_the_filters_and_the_summary_follows(self):
        import vacancy_filters as vf

        def test(app, root):
            self.assertEqual(app.filters_summary.cget("text"), "удалённо · от 80 000 ₽ · без Senior/Lead")
            app.settings_menu.invoke("Фильтры вакансий…")
            dialog = app.filters_dialog
            variables = dialog["variables"]
            self.assertTrue(app.filters_window.winfo_exists())
            self.assertEqual(variables["minimum"].get(), "80000")
            self.assertTrue(variables["exclude_senior"].get())
            self.assertEqual([key for key in vf.EXPERIENCE if variables["experience_" + key].get()], list(vf.EXPERIENCE))
            self.assertEqual(variables["period"].get(), "Любая")
            self.assertEqual(str(dialog["save_button"]["state"]), "normal")
            variables["minimum"].set("100 000")
            variables["no_ceiling"].set(True)
            variables["experience_moreThan6"].set(False)
            variables["period"].set("7 дней")
            variables["not_from_agency"].set(True)
            dialog["words"].insert("1.0", "1С\n  Bitrix  \n\n")
            dialog["employers"].insert("1.0", "https://hh.ru/employer/1740 Пример-Софт\n2748\n")
            root.update()
            dialog["save"]()
            self.assertFalse(app.filters_window)
            saved = json.loads(self.filters_file().read_text(encoding="utf-8"))
            self.assertEqual(saved, vf.Filters(
                salary_minimum=100000, salary_ceiling=None, experience=("noExperience", "between1And3", "between3And6"),
                stop_words=("1С", "Bitrix"), period=7, not_from_agency=True,
                hidden_employers=({"id": "1740", "name": "Пример-Софт"}, {"id": "2748", "name": ""})).data())
            self.assertEqual(app.filters_summary.cget("text"), (
                "удалённо · от 100 000 ₽ · без потолка · без Senior/Lead · опыт: нет опыта, 1–3 года, 3–6 лет"
                " · стоп-слов: 2 · скрыто компаний: 2 · за 7 дн. · без агентств"))
            # Opened again, the window shows the saved values; «Сбросить по умолчанию» fills the defaults.
            app.edit_filters()
            dialog = app.filters_dialog
            self.assertEqual(dialog["variables"]["minimum"].get(), "100000")
            self.assertTrue(dialog["variables"]["no_ceiling"].get())
            self.assertEqual(dialog["words"].get("1.0", "end-1c"), "1С\nBitrix")
            self.assertEqual(dialog["employers"].get("1.0", "end-1c"), "1740 Пример-Софт\n2748")
            dialog["show"](vf.DEFAULTS)
            self.assertEqual(dialog["collect"](), vf.DEFAULTS)
            self.assertEqual(dialog["words"].get("1.0", "end-1c"), "")
            dialog["close"]()
            self.assertEqual(vf.read(self.filters_file()).stop_words, ("1С", "Bitrix"))  # Reset is not saved on its own.
        self.run_app(test, prepare=self.complete_profile)

    def test_filters_window_refuses_values_the_next_run_would_refuse(self):
        def test(app, root):
            app.edit_filters()
            dialog = app.filters_dialog
            variables = dialog["variables"]
            for title, change, message in (
                ("minimum is not a number", lambda: variables["minimum"].set("много"), "Минимум зарплаты"),
                ("minimum too large", lambda: variables["minimum"].set("99999999999"), "Минимум зарплаты"),
                ("ceiling below minimum", lambda: variables["ceiling"].set("50000"), "потолок зарплаты ниже минимума"),
                ("no experience", lambda: [variables["experience_" + key].set(False) for key in (
                    "noExperience", "between1And3", "between3And6", "moreThan6")], "хотя бы один вариант"),
                ("stop word without letters", lambda: dialog["words"].insert("1.0", "***"), "буквами или цифрами"),
                ("repeated stop word", lambda: dialog["words"].insert("1.0", "1С\n1с"), "повторяются"),
                ("employer is not a number", lambda: dialog["employers"].insert("1.0", "Яндекс"), "нужен id компании"),
            ):
                with self.subTest(title):
                    dialog["show"](__import__("vacancy_filters").DEFAULTS)
                    change()
                    app.filters_window.update()
                    dialog["words"].event_generate("<<Edited>>")
                    dialog["employers"].event_generate("<<Edited>>")
                    self.assertIn(message, dialog["error"].cget("text"))
                    self.assertEqual(str(dialog["save_button"]["state"]), "disabled")
                    dialog["save"]()
                    self.assertFalse(self.filters_file().exists())
            dialog["close"]()
        self.run_app(test, prepare=self.complete_profile)

    def test_filters_are_unavailable_during_a_run_and_a_damaged_file_stops_the_start(self):
        def test(app, root):
            app.session = gui_controller.Session("preview", {})
            app.set_busy(True)
            app.edit_filters()
            app.filters_summary.event_generate("<Button-1>")
            self.assertFalse(getattr(app, "filters_window", None))
            app.session = None
            app.set_busy(False)
            self.filters_file().write_text('{"period": 5}', encoding="utf-8")
            app.refresh_filters_summary()
            self.assertIn("Файл фильтров не принят", app.filters_summary.cget("text"))
            self.assertEqual(str(app.filters_summary.cget("style")), "Error.TLabel")
            with patch("gui_controller.Session") as session:
                app.launch("preview")
                app.launch("auto")
                session.assert_not_called()
            self.assertIn("Файл фильтров вакансий не принят", app.dialogs.showerror.call_args.args[1])
            # The window offers the defaults instead of opening on a file nobody can read.
            app.dialogs.askyesno.return_value = False
            app.edit_filters()
            self.assertFalse(getattr(app, "filters_window", None))
            app.dialogs.askyesno.return_value = True
            app.edit_filters()
            self.assertEqual(app.filters_dialog["collect"](), __import__("vacancy_filters").DEFAULTS)
            app.filters_dialog["save"]()
            self.assertEqual(json.loads(self.filters_file().read_text(encoding="utf-8")),
                             __import__("vacancy_filters").DEFAULTS.data())
            self.assertEqual(app.filters_summary.cget("text"), "удалённо · от 80 000 ₽ · без Senior/Lead")
        self.run_app(test, prepare=self.complete_profile)

    def test_worker_builds_the_search_from_the_saved_filters(self):
        import preview
        import send
        import vacancy_filters as vf
        self.assertEqual(gui_worker.environment()["HH_APPLICANT_TOOL_FILTERS_FILE"], str(gui_profile.filters_path()))
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
            gui_profile.initialize()
            gui_profile.save_search("r", "Python")
            vf.save(vf.Filters(salary_minimum=95000, period=3, accredited_it=True, stop_words=("1С",)),
                    gui_profile.filters_path())
            with patch.dict(os.environ, gui_worker.environment()):
                for action, module in (("preview", preview), ("apply", send)):
                    with self.subTest(action), patch.object(module, "run", return_value=0) as run:
                        gui_worker.dispatch(action, gui_controller.action_settings(
                            action, resume="r", search="Python", all_resumes=False, no_letter=False), FakeChannel())
                    argv = run.call_args.args[0]
                    self.assertEqual(argv[argv.index("--salary") + 1], "95000")
                    self.assertEqual(argv[argv.index("--period") + 1], "3")
                    self.assertEqual(argv[argv.index("--label") + 1], "accredited_it")
                    self.assertNotIn("--excluded-filter", argv)
                    self.assertNotIn("--excluded-employer-id", argv)

    def test_a_rejected_provider_key_offers_to_change_it(self):
        app = gui.Application.__new__(gui.Application)
        app.sending = False
        app.stop_reason = "Stopped: openrouter.ai: HTTP 401; check the API key and model access; no automatic replay"
        data = {"done": None, "success": False, "cancelled": False, "forced": False}
        self.assertIn("отклонил запрос (HTTP 401)", app.finish_message(data, "preview"))
        self.assertEqual(app.finish_action()[0], "Изменить ключ")
        app.stop_reason = "Stopped after HTTP 403"
        self.assertIsNone(app.finish_action())

    def test_a_lost_hh_site_login_offers_to_log_in_again(self):
        app = gui.Application.__new__(gui.Application)
        app.sending = False
        app.stop_reason = ("HH web session is not logged in (HTTP 403 for GET https://hh.ru/applicant/my_resumes); "
                           "log in to HH again (GUI: Settings > HH account; CLI: windows/hh-authorize.ps1), then retry")
        data = {"done": None, "success": False, "cancelled": False, "forced": False}
        message = app.finish_message(data, "chats")
        self.assertIn("Вход в HH на сайте истёк", message)
        self.assertNotIn("защитой программы", message)
        app.show_wizard = Mock()
        label, command = app.finish_action()
        self.assertEqual(label, "Войти")
        command()
        app.show_wizard.assert_called_once_with("hh", settings=True)

        # The run marks the site login as lost; only a successful HH login clears the mark.
        app.hh_web_lost = False
        app.stop_chat_wait = app.close_device_window = app.append_log = app.set_busy = Mock()
        app.say, app.root, app.next_hint = Mock(), Mock(), Mock(return_value="")
        app.finish_message, app.finish_severity = Mock(return_value="m"), Mock(return_value="error")
        with patch("gui.attention"):
            app.finish_run(SimpleNamespace(action="chats"), data)
        self.assertTrue(app.hh_web_lost)
        self.assertEqual(app.say.call_args.kwargs["action"][0], "Войти")
        app.stop_reason = None
        with patch("gui_steps.hh_signed_in", return_value=True), patch("gui.attention"):
            app.finish_run(SimpleNamespace(action="hh_login"), data)
            self.assertTrue(app.hh_web_lost)
            app.finish_run(SimpleNamespace(action="hh_login"), data | {"success": True})
        self.assertFalse(app.hh_web_lost)
        app.wizard_settings = True
        app.page_done = Mock(return_value=True)
        app.hh_web_lost = True
        self.assertIn("Вход в HH на сайте истёк", app.page_hint("hh"))
        app.hh_web_lost = False
        self.assertEqual(app.page_hint("hh"), "Готово. Можно закрыть настройки.")


class SearchAllChecks(unittest.TestCase):
    def test_empty_search_uses_hh_suggestions_and_passes_send_validation(self):
        import preview
        import send
        argv = preview.arguments("cfg", "r", "")
        self.assertFalse(any(item.startswith("--search=") for item in argv))
        self.assertIn("--search=Python", preview.arguments("cfg", "r", "Python"))
        with self.assertRaises(SystemExit):
            preview.arguments("cfg", "", "Python")
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
            gui_profile.initialize()
            gui_profile.set_model("offline-model")
            profile = gui_profile.profile_dir()
            send_argv = send.arguments(str(profile), "generic-resume", "")
            with patch.dict(os.environ, gui_worker.environment()):
                args = send.validate(send_argv, profile=profile)
            self.assertIsNone(args.text)  # HH 2.3.7 then reads /resumes/{id}/similar_vacancies.

    def test_upstream_reads_similar_vacancies_without_text(self):
        from hh_applicant_tool.operations.apply_vacancies import Operation
        operation = Operation.__new__(Operation)
        operation.text, operation.total_pages = None, 1
        operation._get_search_params = lambda _page: {}
        client = Mock()
        client.get.return_value = {"items": [], "found": 0, "pages": 0}
        with patch.object(Operation, "api_client", property(lambda _self: client)):
            list(operation._get_vacancies("resume-1"))
        self.assertEqual(client.get.call_args.args[0], "/resumes/resume-1/similar_vacancies")

    def test_empty_search_is_stored_validated_and_accepted_by_worker(self):
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
            gui_profile.save_search("r1", "")
            self.assertEqual(gui_profile.read_searches(), {"r1": ""})
        with self.assertRaises(ValueError):
            gui_profile.validate_searches({"r": "  "})
        for action in ("preview", "apply"):
            settings = gui_controller.action_settings(action, resume="r", search="")
            gui_worker.validate_start(frame(uuid4().hex, "start", {"action": action, "settings": settings}))
            settings = gui_controller.action_settings(action, resume="r", search="   ")
            with self.assertRaises(ProtocolError):
                gui_worker.validate_start(frame(uuid4().hex, "start", {"action": action, "settings": settings}))

    def test_round_robin_turns_empty_search_into_suggestions(self):
        from send_all import apply_round_robin
        tool = Mock()
        tool.get_resumes.return_value = [{"id": "r1", "title": "r1", "status": {"id": "published"}}]
        tool.get_openai_settings.return_value = {}
        operation = SimpleNamespace(tool=tool, text="stale")
        seen = []

        def vacancies(op, resume_id):
            seen.append(op.text)  # Runs on first next(), after the loop set the search.
            yield from ()
        with patch("send_all.selected_resume_context", return_value=nullcontext()), redirect_stdout(StringIO()):
            apply_round_robin(operation, "r1", {"r1": ""}, vacancies)
        self.assertEqual(seen, [None])


class LetterStyleChecks(unittest.TestCase):
    def test_prompt_validation_explains_mistakes(self):
        gui_profile.validate_prompt("Пиши коротко для %(vacancy_name)s, скидка 100%%.")
        for bad, hint in (("", "пуст"), ("%(unknown)s", "Неизвестная подстановка"), ("100% честно", "%%"),
                          ("x" * 8001, "длинный")):
            with self.assertRaises(ValueError) as caught:
                gui_profile.validate_prompt(bad)
            self.assertIn(hint, str(caught.exception))

    def test_set_prompt_replaces_single_and_multiline_values_and_keeps_other_settings(self):
        import tomllib
        templates = ('[general]\ncover_letter_prompt = "old"\nother = 1\n\n[openai.default]\nmodel = "m"\n',
                     '[general]\ncover_letter_prompt = """\nold\nmulti\n"""\nother = 1\n\n[openai.default]\nmodel = "m"\n',
                     '[openai.default]\nmodel = "m"\n\n[general]\nother = 1\n')
        for template in templates:
            with self.subTest(template=template[:40]), tempfile.TemporaryDirectory() as temp, \
                    patch("pathlib.Path.home", return_value=Path(temp)):
                path = gui_profile.profile_dir() / "config.toml"
                path.parent.mkdir(parents=True)
                path.write_text(template, encoding="utf-8")
                prompt = 'Привет "ты"\nстрока два, %(employer_name)s'
                gui_profile.set_prompt(prompt)
                config = tomllib.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(config["general"]["cover_letter_prompt"], prompt)
                self.assertEqual(config["general"]["other"], 1)
                self.assertEqual(config["openai"]["default"]["model"], "m")
                self.assertEqual(gui_profile.read_prompt(), prompt)
                with self.assertRaises(ValueError):
                    gui_profile.set_prompt("%(nope)s")
                self.assertEqual(gui_profile.read_prompt(), prompt)  # A rejected style changes nothing.

    def test_default_prompt_comes_from_the_shipped_template(self):
        self.assertTrue(gui_profile.default_prompt())
        gui_profile.validate_prompt(gui_profile.default_prompt())

    def profile(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = patch("pathlib.Path.home", return_value=Path(temp.name))
        home.start()
        self.addCleanup(home.stop)
        gui_profile.initialize()

    def test_fresh_profile_uses_the_builtin_style(self):
        self.profile()
        styles, active, warning = gui_profile.read_styles()
        self.assertEqual((list(styles), active, warning), (["Исходный"], "Исходный", None))
        self.assertEqual(styles["Исходный"], gui_profile.default_prompt())

    def test_old_single_style_profile_migrates_without_losing_text(self):
        self.profile()
        old = "Мой старый стиль для %(vacancy_name)s."
        gui_profile.set_prompt(old)
        styles, active, warning = gui_profile.read_styles()
        self.assertEqual(active, "Мой стиль")
        self.assertEqual(styles["Мой стиль"], old)
        self.assertIsNone(warning)
        self.assertEqual(gui_profile.read_prompt(), old)
        self.assertTrue(gui_profile.styles_path().is_file())  # Migrated once, not on every start.
        gui_profile.activate_style("Исходный")
        self.assertEqual(gui_profile.read_styles()[0]["Мой стиль"], old)

    def test_create_rename_duplicate_delete_and_activate(self):
        self.profile()
        self.assertEqual(gui_profile.save_style("Официальный", "Вы, коротко, %(employer_name)s."), "Официальный")
        self.assertEqual(gui_profile.read_prompt(), "Вы, коротко, %(employer_name)s.")  # Active = used.
        copy = gui_profile.duplicate_style("Официальный")
        self.assertEqual(copy, "Официальный (копия)")
        self.assertEqual(gui_profile.duplicate_style("Официальный"), "Официальный (копия) 2")
        self.assertEqual(gui_profile.rename_style(copy, "English"), "English")
        styles, active, _ = gui_profile.read_styles()
        self.assertEqual(list(styles), ["Исходный", "Официальный", "English", "Официальный (копия) 2"])
        self.assertEqual(active, "Официальный (копия) 2")
        gui_profile.activate_style("English")
        self.assertEqual(gui_profile.read_prompt(), "Вы, коротко, %(employer_name)s.")
        gui_profile.save_style("English", "Write in English for %(vacancy_name)s.")
        self.assertEqual(gui_profile.read_prompt(), "Write in English for %(vacancy_name)s.")
        gui_profile.delete_style("English")  # The active style: "Исходный" takes over.
        styles, active, _ = gui_profile.read_styles()
        self.assertNotIn("English", styles)
        self.assertEqual(active, "Исходный")
        self.assertEqual(gui_profile.read_prompt(), gui_profile.default_prompt())

    def test_builtin_style_cannot_be_changed_renamed_or_deleted_but_can_be_duplicated(self):
        self.profile()
        for action in (lambda: gui_profile.save_style("Исходный", "x"),
                       lambda: gui_profile.rename_style("Исходный", "Другой"),
                       lambda: gui_profile.delete_style("Исходный")):
            with self.assertRaisesRegex(ValueError, "Исходный"):
                action()
        name = gui_profile.duplicate_style("Исходный")
        self.assertEqual(gui_profile.read_styles()[0][name], gui_profile.default_prompt())

    def test_names_and_bad_placeholders_are_rejected_without_changes(self):
        self.profile()
        gui_profile.save_style("Один", "Текст.")
        before = gui_profile.styles_path().read_text(encoding="utf-8")
        for name in ("", "   ", "x" * 61, "один", "ИСХОДНЫЙ"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                gui_profile.save_style(name, "Текст.")
        with self.assertRaisesRegex(ValueError, "Неизвестная подстановка"):
            gui_profile.save_style("Два", "%(nope)s")
        with self.assertRaisesRegex(ValueError, "%%"):
            gui_profile.save_style("Один", "100%")
        self.assertEqual(gui_profile.styles_path().read_text(encoding="utf-8"), before)
        self.assertEqual(gui_profile.read_prompt(), "Текст.")

    def test_style_limit(self):
        self.profile()
        for number in range(gui_profile.MAX_STYLES):
            gui_profile.save_style(f"Стиль {number}", "Текст.")
        with self.assertRaisesRegex(ValueError, "Удали"):
            gui_profile.save_style("Ещё один", "Текст.")

    def test_damaged_styles_file_falls_back_to_builtin_and_is_kept(self):
        self.profile()
        gui_profile.save_style("Один", "Текст.")
        for damaged in ("{not json", '{"v": 1, "active": "Нет такого", "styles": {}}',
                        '{"v": 1, "active": "Один", "styles": {"Один": "%(nope)s"}}', "[]"):
            with self.subTest(damaged=damaged):
                gui_profile.styles_path().write_text(damaged, encoding="utf-8")
                styles, active, warning = gui_profile.read_styles()
                self.assertEqual((list(styles), active), (["Исходный"], "Исходный"))
                self.assertIn("повреждён", warning)
        gui_profile.save_style("Новый", "Снова работает.")
        self.assertEqual(gui_profile.read_styles()[1], "Новый")
        self.assertTrue(gui_profile.styles_path().with_name("letter-styles.json.damaged").is_file())

    def test_real_tk_search_mode_and_letter_style_dialog(self):
        import tkinter as tk
        from tkinter import ttk
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest("Tk display unavailable: " + type(error).__name__)
        root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
                app = gui.Application(root, tk, ttk, Mock())
                app.resumes = [{"id": "r1", "title": "Resume"}]
                app.resume_box.configure(values=["Resume"])
                app.resume_box.current(0)
                app.select_resume()
                self.assertFalse(app.progress_state().search)
                app.search_mode.set("all")
                app.select_search_mode()
                self.assertTrue(app.progress_state().search)
                self.assertEqual(str(app.search_entry["state"]), "disabled")
                self.assertEqual(gui_profile.read_searches(), {"r1": ""})
                self.assertTrue(app.save())
                self.assertEqual(app.search_value(), "")
                app.search_mode.set("query")
                app.select_resume()  # A saved "" restores the "all" mode.
                self.assertEqual(app.search_mode.get(), "all")

                app.edit_letter_style()
                editor, save_button, error, check = app.style_controls
                # Ctrl+A, Ctrl+C, Ctrl+V by Windows key codes, which the Russian layout keeps.
                editor.delete("1.0", "end")
                editor.insert("1.0", "Привет")
                # The dialog of a withdrawn root never gets focus, so Tk would drop
                # generated key events; call the bound handler with the event it reads.
                self.assertTrue(editor.bind("<Control-KeyPress>"))
                press = lambda code: editor.clipboard_keys(SimpleNamespace(keycode=code))
                press(65)
                press(67)
                self.assertEqual(root.clipboard_get(), "Привет")
                root.clipboard_clear()
                root.clipboard_append("%(broken)s")
                press(86)  # Paste replaces the selection.
                self.assertEqual(editor.get("1.0", "end-1c"), "%(broken)s")
                self.assertEqual(str(save_button["state"]), "disabled")  # Paste re-validates at once.
                editor.delete("1.0", "end")
                editor.insert("1.0", "%(broken)s")
                check()
                self.assertEqual(str(save_button["state"]), "disabled")
                self.assertIn("Неизвестная подстановка", error["text"])
                editor.delete("1.0", "end")
                editor.insert("1.0", "Коротко и на «ты» для %(vacancy_name)s.")
                check()
                self.assertEqual(str(save_button["state"]), "normal")
                save_button.invoke()
                self.assertEqual(gui_profile.read_prompt(), "Коротко и на «ты» для %(vacancy_name)s.")
                self.assertIsNone(app.style_window)
                # Editing "Исходный" saved a new style; step 3 shows and selects it.
                self.assertEqual(gui_profile.read_styles()[1], "Мой стиль")
                self.assertEqual(app.style_name.get(), "Мой стиль")
                self.assertEqual(list(app.style_box["values"]), ["Исходный", "Мой стиль"])

                app.edit_letter_style()
                dialog = app.style_dialog
                editor = app.style_controls[0]
                answers = iter(["Официальный", "Formal"])
                app.ask_style_name = lambda _title, _initial="": next(answers)
                dialog["duplicate"]()
                self.assertEqual(dialog["chosen"].get(), "Официальный")
                self.assertEqual(editor.get("1.0", "end-1c"), "Коротко и на «ты» для %(vacancy_name)s.")
                dialog["rename"]()
                self.assertEqual(dialog["chosen"].get(), "Formal")
                app.dialogs.askyesno.return_value = True
                dialog["delete"]()
                self.assertNotIn("Formal", gui_profile.read_styles()[0])
                dialog["show"]("Исходный")
                self.assertEqual(str(dialog["delete_button"]["state"]), "disabled")
                self.assertEqual(str(dialog["rename_button"]["state"]), "disabled")
                self.assertIn("не меняется", dialog["note"]["text"])
                app.style_window.destroy()
                app.style_window = None

                # Step 3 selector switches the style used by the next preview.
                app.style_name.set("Исходный")
                app.select_style()
                self.assertEqual(gui_profile.read_prompt(), gui_profile.default_prompt())
                app.set_busy(True)
                self.assertEqual(str(app.style_box["state"]), "disabled")
                app.set_busy(False)
                self.assertEqual(str(app.style_box["state"]), "readonly")
        finally:
            root.destroy()


class ProviderChecks(unittest.TestCase):
    API = "https://api.example.com/v1"

    def tearDown(self):
        import ai_provider
        ai_provider.activate(ai_provider.Provider(ai_provider.CHATMOCK, ai_provider.CHATMOCK_URL))
        ai_provider.activate_fallbacks(())
        ai_provider.on_event = None

    def chain(self, *replies):
        """A primary OpenRouter client and a recording transport for the fallback chain tests (#10)."""
        import ai_provider
        provider = ai_provider.parse("https://openrouter.ai/api/v1")
        client = SimpleNamespace(base_url=provider.base_url, api_key="sk-or-primary")
        calls, queue_ = [], list(replies)

        def original(client_, payload):
            calls.append((client_.base_url, client_.api_key, payload["model"]))
            return queue_.pop(0)
        events = []
        ai_provider.on_event = lambda name, data: events.append((name, data))
        return ai_provider.tuned_request(original, provider), client, calls, events

    @staticmethod
    def reply(status=200, content="Письмо", text="", headers=None):
        response = Mock(status_code=status, text=text, headers=headers or {})
        response.json.return_value = {"choices": [{"message": {"content": content}}]}
        return response

    def test_fallback_chain_moves_on_and_rests_models_until_their_reset(self):
        import ai_provider
        groq = ai_provider.Fallback(ai_provider.parse("https://api.groq.com/openai/v1"), "llama", "gsk-groq")
        local = ai_provider.Fallback(ai_provider.parse("http://127.0.0.1:11434/v1"), "qwen")
        ai_provider.activate_fallbacks([groq, local])
        daily = self.reply(429, text="Rate limit exceeded: free-models-per-day")
        wrapped, client, calls, events = self.chain(daily, self.reply(content="От Groq"))
        result = wrapped(client, {"model": "openrouter/free", "messages": []})
        self.assertEqual(result.json()["choices"][0]["message"]["content"], "От Groq")
        # Each key reaches only its own host; the client is restored after the call.
        self.assertEqual(calls, [("https://openrouter.ai/api/v1", "sk-or-primary", "openrouter/free"),
                                 ("https://api.groq.com/openai/v1", "gsk-groq", "llama")])
        self.assertEqual((client.base_url, client.api_key), ("https://openrouter.ai/api/v1", "sk-or-primary"))
        self.assertEqual(events, [("model_switch", {"model": "openrouter.ai · openrouter/free",
                                                    "reason": "daily_limit"}),
                                  ("model_used", "api.groq.com · llama")])
        # The spent OpenRouter quota is not asked again in this run; Groq now rests a minute.
        calls.clear()
        wrapped2, _, calls2, events2 = self.chain(self.reply(429, text="slow down"), self.reply(content=""),
                                                  self.reply(content=""))
        result = wrapped2(client, {"model": "openrouter/free"})
        self.assertEqual([call[0] for call in calls2], ["https://api.groq.com/openai/v1",
                                                         "http://127.0.0.1:11434/v1", "http://127.0.0.1:11434/v1"])
        self.assertEqual(calls2[1][1], None)  # No key goes to the local model.
        self.assertEqual([data["reason"] for name, data in events2 if name == "model_switch"],
                         ["rate_limit", "empty"])
        self.assertEqual(result.status_code, 200)  # The last answer is returned for upstream to judge.
        detail = ai_provider.failure_detail()
        self.assertIn("fallback list exhausted", detail)
        self.assertRegex(detail, r"reset_epoch=\d{10}")
        # OpenRouter and Groq rest; the local model answers 404 and leaves the list for this run.
        wrapped3, _, calls3, _ = self.chain(self.reply(404, text="no such model"))
        self.assertEqual(wrapped3(client, {"model": "openrouter/free"}).status_code, 404)
        self.assertEqual(calls3, [("http://127.0.0.1:11434/v1", None, "qwen")])
        # Every model rests: an answer like a rate limit, without any request.
        wrapped4, _, calls4, _ = self.chain()
        self.assertEqual(wrapped4(client, {"model": "openrouter/free"}).status_code, 429)
        self.assertEqual(calls4, [])
        self.assertIn("fallback list exhausted", ai_provider.failure_detail())

    def test_groq_speech_models_are_hidden_and_a_tested_default_is_picked(self):
        import ai_provider
        groq = ai_provider.parse("https://api.groq.com/openai/v1")
        listed = ai_provider.model_ids(groq, [{"id": name} for name in (
            "canopylabs/orpheus-v1-english", "canopylabs/orpheus-arabic-saudi", "playai-tts", "allam-2-7b",
            "openai/gpt-oss-120b", "qwen/qwen3.8-27b")])
        self.assertEqual(listed, ["allam-2-7b", "openai/gpt-oss-120b", "qwen/qwen3.8-27b"])
        self.assertEqual(ai_provider.preferred_model(groq, listed), "openai/gpt-oss-120b")
        self.assertEqual(ai_provider.preferred_model(groq, ["allam-2-7b"]), "allam-2-7b")
        self.assertEqual(ai_provider.preferred_model(ai_provider.parse("https://openrouter.ai/api/v1"),
                                                     ["x:free", "openrouter/free"]), "openrouter/free")
        self.assertEqual(ai_provider.preferred_model(ai_provider.parse(self.API), ["b", "a"]), "b")
        self.assertIsNone(ai_provider.preferred_model(groq, []))

    def test_provider_error_code_is_named_but_never_free_text(self):
        import ai_provider
        from gui_steps import readable_reason

        def answer(error):
            response = Mock(status_code=400, text="", headers={})
            response.json.return_value = {"error": error}
            return response
        self.assertEqual(ai_provider.error_code(answer({"message": "SECRET text", "code": "model_terms_required"})),
                         "model_terms_required")
        self.assertEqual(ai_provider.error_code(answer({"type": "invalid_request_error"})), "invalid_request_error")
        for bad in ({"code": "has space"}, {"code": "x" * 65}, {"code": 400}, "text", None):
            with self.subTest(bad=bad):
                self.assertIsNone(ai_provider.error_code(answer(bad)))
        wrapped, client, _calls, _events = self.chain(answer({"code": "model_terms_required", "message": "SECRET"}))
        wrapped(client, {"model": "canopylabs/orpheus-v1-english"})
        detail = ai_provider.failure_detail()
        self.assertEqual(detail, "openrouter.ai: HTTP 400 (model_terms_required)")
        self.assertIn("требует принять условия", readable_reason("Stopped: " + detail + "; no automatic replay"))
        self.assertIn("больше нет", readable_reason("Stopped: api.groq.com: HTTP 404 (model_not_found); x"))

    def test_unreachable_fallback_moves_on_and_a_total_loss_stays_a_network_failure(self):
        import ai_provider
        local = ai_provider.Fallback(ai_provider.parse("http://127.0.0.1:11434/v1"), "qwen")
        groq = ai_provider.Fallback(ai_provider.parse("https://api.groq.com/openai/v1"), "llama", "gsk")
        ai_provider.activate_fallbacks([local, groq])
        _, client, calls, events = self.chain()  # Only the client and the event list are reused.
        # This transport raises when it meets an exception in its queue.
        replies = [self.reply(503, text="down"), requests.ConnectionError("refused"), self.reply(content="Ок")]

        def original(client_, payload):
            calls.append((client_.base_url, payload["model"]))
            item = replies.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        wrapped = ai_provider.tuned_request(original, ai_provider.parse("https://openrouter.ai/api/v1"))
        self.assertEqual(wrapped(client, {"model": "m"}).json()["choices"][0]["message"]["content"], "Ок")
        self.assertEqual([data["reason"] for name, data in events if name == "model_switch"],
                         ["unavailable", "unavailable"])
        self.assertEqual(client.base_url, "https://openrouter.ai/api/v1")
        replies[:] = [self.reply(503), requests.ConnectionError("refused"), self.reply(503)]
        ai_provider._excluded.clear()
        wrapped(client, {"model": "m"})  # Answers came: the last one is returned, nothing raised.
        replies[:] = [requests.ConnectionError("a"), requests.ConnectionError("b"), requests.ConnectionError("c")]
        with self.assertRaises(requests.ConnectionError):
            wrapped(client, {"model": "m"})
        self.assertEqual(client.base_url, "https://openrouter.ai/api/v1")

    def test_fallback_switch_reasons_and_what_stays_put(self):
        import ai_provider
        cases = ((self.reply(403, text="This model is not available in your region."), "region"),
                 (self.reply(401, text="bad key"), "key"), (self.reply(404, text="no model"), "unavailable"),
                 (self.reply(503, text="down"), "unavailable"), (self.reply(content=" "), "empty"),
                 (self.reply(400, text="Reasoning is mandatory"), "reasoning"),
                 (self.reply(400, text="bad request"), None), (self.reply(), None))
        for response, reason in cases:
            with self.subTest(reason=reason, status=response.status_code):
                self.assertEqual(ai_provider.switch_reason(response), reason)
        # Without a fallback list nothing rests: one model, as before (#10 changes nothing there).
        wrapped, client, calls, events = self.chain(self.reply(429, text="free-models-per-day"))
        self.assertEqual(wrapped(client, {"model": "m"}).status_code, 429)
        self.assertEqual(events, [])
        self.assertEqual(ai_provider._excluded, {})

    def test_guards_admit_fallback_providers_only(self):
        import ai_provider
        import preview_hh
        ai_provider.activate(ai_provider.parse("https://openrouter.ai/api/v1"))
        ai_provider.activate_fallbacks([ai_provider.Fallback(ai_provider.parse("https://api.groq.com/openai/v1"),
                                                             "llama", "gsk")])
        self.assertTrue(preview_hh.allowed_request("POST", "https://api.groq.com/openai/v1/chat/completions"))
        self.assertTrue(preview_hh.allowed_request("GET", "https://api.groq.com/openai/v1/models"))
        self.assertTrue(ai_provider.generation("POST", "https://api.groq.com/openai/v1/chat/completions"))
        for method, url in (("POST", "https://api.groq.com/openai/v1/other"),
                            ("POST", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"),
                            ("POST", "https://api.groq.com/openai/v1/chat/completions?x=1")):
            with self.subTest(url=url):
                self.assertFalse(preview_hh.allowed_request(method, url))
        ai_provider.activate_fallbacks(())
        self.assertFalse(preview_hh.allowed_request("POST", "https://api.groq.com/openai/v1/chat/completions"))

    def test_free_chain_uses_every_keyed_free_api_in_catalog_order(self):
        import ai_provider
        keys = {"api.groq.com": "gsk", "openrouter.ai": "sk-or"}  # No Gemini key.
        chain = ai_provider.free_chain(lambda provider: keys.get(urlsplit(provider.base_url).hostname))
        expected = [(base, model) for base, model in ai_provider.FREE_MODELS
                    if urlsplit(base).hostname in keys]
        self.assertEqual([(entry.provider.base_url, entry.model) for entry in chain], expected)
        self.assertEqual(chain[0].model, "openai/gpt-oss-120b")
        self.assertTrue(all(entry.key == keys[urlsplit(entry.provider.base_url).hostname] for entry in chain))
        self.assertEqual(ai_provider.free_chain(lambda _provider: None), ())
        # Every catalog model is a chat model the list filter keeps.
        for base, model in ai_provider.FREE_MODELS:
            with self.subTest(model=model):
                provider = ai_provider.parse(base)
                self.assertEqual(ai_provider.model_ids(provider, [{"id": ("models/" if "googleapis" in base
                                                                          else "") + model}]), [model])
        gemini = ai_provider.parse("https://generativelanguage.googleapis.com/v1beta/openai")
        with patch("ai_provider.read_key", side_effect=lambda provider, api=None: "k" if provider.base_url.endswith(
                "/v1") and "groq" in provider.base_url else None):
            self.assertTrue(ai_provider.ready(gemini))  # Any free key will do in the free mode.
        with patch("ai_provider.read_key", return_value=None):
            self.assertFalse(ai_provider.ready(gemini))

    def test_auto_chain_ignores_the_configured_model(self):
        import ai_provider
        groq = ai_provider.Fallback(ai_provider.parse("https://api.groq.com/openai/v1"), "openai/gpt-oss-120b", "gsk")
        gemini = ai_provider.Fallback(ai_provider.parse(
            "https://generativelanguage.googleapis.com/v1beta/openai"), "gemini-3.5-flash", "gem")
        ai_provider.activate_fallbacks([groq, gemini], auto=True)
        wrapped, client, calls, events = self.chain(self.reply(429, text="slow"), self.reply(content="Письмо"))
        result = wrapped(client, {"model": "CHOOSE_AFTER_LOGIN"})
        self.assertEqual(result.json()["choices"][0]["message"]["content"], "Письмо")
        self.assertEqual(calls, [("https://api.groq.com/openai/v1", "gsk", "openai/gpt-oss-120b"),
                                 ("https://generativelanguage.googleapis.com/v1beta/openai", "gem", "gemini-3.5-flash")])
        self.assertEqual(events[-1], ("model_used", "generativelanguage.googleapis.com · gemini-3.5-flash"))
        ai_provider.activate_fallbacks([groq], auto=True)  # One model is still swapped in, not the config one.
        wrapped, client, calls, _ = self.chain(self.reply(content="Ок"))
        wrapped(client, {"model": "CHOOSE_AFTER_LOGIN"})
        self.assertEqual(calls, [("https://api.groq.com/openai/v1", "gsk", "openai/gpt-oss-120b")])

    def test_worker_free_mode_needs_no_model_and_checks_the_catalog(self):
        import ai_provider
        reader, writer = Reader(), Writer()
        settings = gui_controller.action_settings("preview", resume="r", search="Python")
        reader.put(frame(uuid4().hex, "start", {"action": "preview", "settings": settings}))
        seen = {}

        def dispatch(_action, _settings, _channel):
            seen.update(auto=ai_provider._auto, chain=[entry.model for entry in ai_provider.fallbacks()])
            return 0
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)), \
             patch("ai_provider.read_key", side_effect=lambda provider, api=None: "gsk" if "groq" in provider.base_url
                   else None), patch("gui_worker.dispatch", dispatch):
            gui_profile.set_provider("https://openrouter.ai/api/v1")  # No OpenRouter key, no model: still fine.
            self.assertEqual(gui_worker.worker_main(reader, writer), 0)
        reader.put("")
        self.assertEqual(seen, {"auto": True, "chain": ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"]})
        # «Проверить подключение» in the free mode lists which built-in models are still there.
        ai_provider.activate(ai_provider.parse("https://api.groq.com/openai/v1"))
        ai_provider.activate_fallbacks(ai_provider.free_chain(lambda provider: "gsk" if "groq" in provider.base_url
                                                              else None), auto=True)
        listed = Mock(status_code=200)
        listed.json.return_value = {"data": [{"id": "openai/gpt-oss-120b"}, {"id": "canopylabs/orpheus-v1-english"}]}
        channel = FakeChannel()
        with patch("requests.get", return_value=listed) as get:
            self.assertEqual(gui_worker.dispatch("models", {}, channel), 0)
        get.assert_called_once()  # One list per provider, not per model; no generation.
        self.assertEqual(channel.events, [
            ("fallback_check", [{"model": "api.groq.com · openai/gpt-oss-120b", "state": "ok"},
                                {"model": "api.groq.com · qwen/qwen3.8-27b", "state": "missing"}]),
            ("models", ["api.groq.com · openai/gpt-oss-120b"])])

    def test_real_tk_free_mode_has_no_model_choice_and_journals_switches(self):
        import tkinter as tk
        from tkinter import ttk
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest("Tk display unavailable: " + type(error).__name__)
        root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)), \
                 patch("ai_provider.read_key", return_value="sk"):
                gui_profile.set_provider("https://api.groq.com/openai/v1")
                app = gui.Application(root, tk, ttk, Mock())
                self.assertFalse(hasattr(app, "models"))  # No model list to choose from.
                self.assertFalse(hasattr(app, "edit_fallbacks"))
                self.assertTrue(app.progress_state().model)
                self.assertIn("Модели выбирает приложение: ключи — OpenRouter, Gemini, Groq",
                              str(app.model_state["text"]))
                app.session = gui_controller.Session("models", {})
                app.handle_frame(frame(app.session.run, "event", {"name": "models", "data": ["a", "b"]}))
                self.assertEqual(app.model.get(), "")  # The free mode stores no model.
                self.assertIn("Доступно бесплатных моделей: 2", "\n".join(app.log_lines))
                app.session = gui_controller.Session("apply", {})
                app.prepare_run_view("apply", 1)
                for name, data in (("model_switch", {"model": "api.groq.com · openai/gpt-oss-120b",
                                                     "reason": "rate_limit"}),
                                   ("model_used", "api.groq.com · qwen/qwen3.8-27b"),
                                   ("fallback_check", [{"model": "api.groq.com · x", "state": "http_401"}])):
                    app.handle_frame(frame(app.session.run, "event", {"name": name, "data": data}))
                journal = "\n".join(app.log_lines)
                self.assertIn("пропущена: провайдер ограничил частоту запросов. Пробую следующую", journal)
                self.assertIn("Текст написала модель api.groq.com · qwen/qwen3.8-27b", journal)
                self.assertIn("Бесплатная модель api.groq.com · x: провайдер ответил HTTP 401", journal)
                app.handle_frame(frame(app.session.run, "review", {"kind": "application", "context": "V",
                    "text": "Письмо", "options": []}))
                self.assertIn("Написала модель: api.groq.com · qwen/qwen3.8-27b", str(app.letter_label["text"]))
                # A run starts without any stored model.
                app.session = None
                with patch("gui_controller.Session") as session:
                    app.resumes, app.searches = [{"id": "r", "title": "R"}], {"r": "Python"}
                    for box in (app.resume_box, app.resume_box_main):
                        box.configure(values=["R"])
                    app.resume_box.current(0)
                    app.search.set("Python")
                    app.dialogs = Mock()
                    app.launch("preview")
                    app.dialogs.showerror.assert_not_called()
                    session.return_value.start.assert_called_once()
        finally:
            root.destroy()

    def test_base_url_decides_kind_and_rejects_unsafe_addresses(self):
        import ai_provider
        self.assertEqual(ai_provider.parse("http://127.0.0.1:8000/v1/").kind, ai_provider.CHATMOCK)
        self.assertEqual(ai_provider.parse(self.API).kind, ai_provider.OPENAI)
        self.assertEqual(ai_provider.parse("http://localhost:11434/v1").kind, ai_provider.LOCAL)
        for bad in ("", "http://api.example.com/v1", "https://user:pw@api.example.com/v1",
                    "https://api.example.com/v1?x=1", "https://api.hh.ru/v1", "https://192.168.1.5/v1",
                    "http://127.0.0.1/v1", "http://127.0.0.1:8000/other", "ftp://api.example.com"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ai_provider.parse(bad)
        with self.assertRaises(ValueError):
            ai_provider.parse(self.API, allow_external=False)  # CLI profiles keep ChatMock.

    def test_only_active_provider_model_routes_pass_the_guards(self):
        import ai_provider
        import preview_hh
        import reply_chats
        ai_provider.activate(ai_provider.parse(self.API))
        allowed = (("GET", self.API + "/models"), ("POST", self.API + "/chat/completions"))
        blocked = (("POST", self.API + "/models"), ("GET", "https://api.example.com/v2/models"),
                   ("POST", "https://evil.example.com/v1/chat/completions"),
                   ("POST", self.API + "/chat/completions?x=1"),
                   ("POST", "http://127.0.0.1:8000/v1/chat/completions"),  # ChatMock is not active now.
                   ("GET", "http://127.0.0.1:8000/health"))
        for method, url in allowed:
            with self.subTest(url=url):
                self.assertTrue(preview_hh.allowed_request(method, url))
                self.assertTrue(reply_chats.allowed_read(requests.Request(method, url).prepare()))
        for method, url in blocked:
            with self.subTest(url=url):
                self.assertFalse(preview_hh.allowed_request(method, url))
                self.assertFalse(reply_chats.allowed_read(requests.Request(method, url).prepare()))
        self.assertTrue(preview_hh.allowed_request("GET", "https://api.hh.ru/resumes/mine"))
        self.assertEqual(reply_chats.request_target(requests.Request("POST", self.API + "/chat/completions").prepare()),
                         "OpenAI-совместимый API: completions")

    def test_key_is_added_only_for_the_provider_base_url(self):
        import ai_provider
        provider = ai_provider.parse(self.API)
        original = lambda _tool, section=None: {"base_url": self.API if section != "other" else "https://x.example/v1"}
        wrapped = ai_provider.keyed_config(original, provider, "sk-test")
        self.assertEqual(wrapped(None)["api_key"], "sk-test")
        self.assertNotIn("api_key", wrapped(None, "other"))
        self.assertNotIn("api_key", ai_provider.keyed_config(original, provider, None)(None))

    def test_openrouter_turns_reasoning_off_and_falls_back_when_mandatory(self):
        import ai_provider

        def reply(status=200, content="Письмо", text=""):
            response = Mock(status_code=status, text=text)
            response.json.return_value = {"choices": [{"message": {"content": content}}]}
            return response
        provider = ai_provider.parse("https://openrouter.ai/api/v1")
        client = SimpleNamespace(base_url="https://openrouter.ai/api/v1/")
        sent = []

        def run(*replies):
            sent.clear()
            queue_ = list(replies)
            original = lambda _client, payload: (sent.append(payload), queue_.pop(0))[1]
            return ai_provider.tuned_request(original, provider)(client, {"model": "m"})
        self.assertEqual(run(reply()).json()["choices"][0]["message"]["content"], "Письмо")
        self.assertEqual(sent, [{"model": "m", "reasoning": {"enabled": False}}])
        run(reply(400, text='{"error":{"message":"Reasoning is mandatory for this endpoint"}}'), reply())
        self.assertEqual(sent, [{"model": "m", "reasoning": {"enabled": False}}, {"model": "m"}])
        self.assertEqual(run(reply(400, text="other")).status_code, 400)
        self.assertEqual(len(sent), 1)  # Other errors are not resent.
        # An empty answer (reasoning ate the turn) gets exactly one more attempt.
        self.assertEqual(run(reply(content=""), reply(content=None)).json()["choices"][0]["message"]["content"], None)
        self.assertEqual(len(sent), 2)
        run(reply(content="  "), reply())
        self.assertEqual(len(sent), 2)

    def test_provider_failure_is_named_without_its_body_or_chatmock(self):
        import ai_provider
        import send
        provider = ai_provider.parse("https://openrouter.ai/api/v1")
        client = SimpleNamespace(base_url=provider.base_url)
        daily = Mock(status_code=429, text='{"error":{"message":"Rate limit exceeded: free-models-per-day. sk-or-x"}}')
        mandatory = Mock(status_code=400, text="Reasoning is mandatory for this endpoint")
        replies = [mandatory, daily]
        wrapped = ai_provider.tuned_request(lambda _client, _payload: replies.pop(0), provider)
        wrapped(client, {"model": "openrouter/free"})
        detail = ai_provider.failure_detail()
        self.assertIn("openrouter.ai: daily limit of free model requests reached (HTTP 429)", detail)
        self.assertNotIn("sk-or-x", detail)
        ai_provider.activate(provider)
        reason = send.generation_failure_detail(RuntimeError("upstream text sk-or-x"))
        self.assertTrue(reason.startswith("openrouter.ai: daily limit"))
        self.assertNotIn("ChatMock", reason)
        for status, text, expected in ((429, "busy", "rate limit (HTTP 429)"), (401, "", "check the API key"),
                                       (500, "", "openrouter.ai: HTTP 500")):
            replies[:] = [Mock(status_code=status, text=text)] * 2
            wrapped(client, {"model": "m", "reasoning": {"effort": "low"}})
            with self.subTest(status=status):
                self.assertIn(expected, ai_provider.failure_detail())
        replies[:] = [Mock(status_code=200, text="", json=lambda: {"choices": [{"message": {"content": "ok"}}]})]
        wrapped(client, {"model": "m"})
        self.assertIsNone(ai_provider.failure_detail())  # A success clears the last failure.
        self.assertEqual(send.generation_failure_detail(RuntimeError()), "AI provider request failed; no automatic replay")

    def test_tuned_request_leaves_other_clients_and_providers_alone(self):
        import ai_provider
        sent = []
        original = lambda client, payload: (sent.append(payload), Mock(status_code=200, json=lambda: {
            "choices": [{"message": {"content": ""}}]}))[1]
        wrapped = ai_provider.tuned_request(original, ai_provider.parse("https://openrouter.ai/api/v1"))
        wrapped(SimpleNamespace(base_url="http://127.0.0.1:8000/v1"), {"model": "m"})  # Captcha or other client.
        self.assertEqual(sent, [{"model": "m"}])
        sent.clear()
        api = ai_provider.tuned_request(original, ai_provider.parse(self.API))
        api(SimpleNamespace(base_url=self.API), {"model": "m"})
        self.assertEqual(sent, [{"model": "m"}, {"model": "m"}])  # No reasoning field; one retry on empty.

    def test_external_providers_get_room_for_reasoning_tokens(self):
        import ai_provider
        minimum = ai_provider.REASONING_MIN_TOKENS
        for base_url, expected in ((self.API, minimum), ("http://127.0.0.1:11434/v1", minimum),
                                   (ai_provider.CHATMOCK_URL, 500)):
            with self.subTest(base_url=base_url):
                provider = ai_provider.parse(base_url)
                wrapped = ai_provider.keyed_config(
                    lambda _tool, section=None: {"base_url": base_url, "max_completion_tokens": 500}, provider, None)
                self.assertEqual(wrapped(None)["max_completion_tokens"], expected)
        provider = ai_provider.parse(self.API)
        larger = ai_provider.keyed_config(
            lambda _tool: {"base_url": self.API, "max_completion_tokens": minimum * 2}, provider, None)
        self.assertEqual(larger(None)["max_completion_tokens"], minimum * 2)  # A larger limit stays.
        other = ai_provider.keyed_config(
            lambda _tool: {"base_url": "https://x.example/v1", "max_completion_tokens": 500}, provider, None)
        self.assertEqual(other(None)["max_completion_tokens"], 500)  # Not the provider's own config.

    def test_send_validation_accepts_provider_only_in_the_gui_profile(self):
        import send
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
            gui_profile.initialize()
            gui_profile.set_provider(self.API)
            gui_profile.set_model("offline-model")
            profile = gui_profile.profile_dir()
            argv = send.arguments(str(profile), "r", "Python")
            with patch.dict(os.environ, gui_worker.environment()):
                send.validate(argv, profile=profile)
            import ai_provider
            self.assertEqual(ai_provider.active().kind, ai_provider.OPENAI)
            self.assertNotIn("api_key", (profile / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual(gui_profile.read_provider().base_url, self.API)

    def test_switching_provider_clears_the_old_model(self):
        import tomllib
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
            gui_profile.set_model("gpt-5")
            gui_profile.set_provider("http://127.0.0.1:11434/v1")
            config = tomllib.loads((gui_profile.profile_dir() / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual(config["openai"]["default"]["model"], "CHOOSE_AFTER_LOGIN")
            self.assertEqual(config["openai"]["default"]["base_url"], "http://127.0.0.1:11434/v1")

    def test_worker_lists_models_with_key_in_memory_only(self):
        import ai_provider
        ai_provider.activate(ai_provider.parse(self.API))
        channel = FakeChannel()
        response = Mock(status_code=200)
        response.json.return_value = {"data": [{"id": "model-a"}, {"id": 5}]}
        with patch("ai_provider.read_key", return_value="sk-secret"), \
             patch("requests.get", return_value=response) as get:
            self.assertEqual(gui_worker.dispatch("models", {}, channel), 0)
        self.assertEqual(get.call_args.args[0], self.API + "/models")
        self.assertEqual(get.call_args.kwargs["headers"], {"Authorization": "Bearer sk-secret"})
        self.assertEqual(channel.events, [("models", ["model-a"])])
        self.assertNotIn("sk-secret", json.dumps(dict(os.environ)))

    def test_worker_refuses_external_provider_without_key(self):
        reader, writer = Reader(), Writer()
        reader.put(frame(uuid4().hex, "start", {"action": "models", "settings": {}}))
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)), \
             patch("ai_provider.read_key", return_value=None), patch("gui_worker.dispatch") as dispatch:
            gui_profile.set_provider(self.API)
            self.assertEqual(gui_worker.worker_main(reader, writer), 1)
            dispatch.assert_not_called()
        reader.put("")
        self.assertFalse(writer.items[-1]["payload"]["success"])

    def test_chatmock_gateway_starts_only_for_the_chatmock_provider(self):
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
            self.assertTrue(gui_runtime.provider_uses_gateway())  # No profile yet: ChatMock.
            gui_profile.set_provider(self.API)
            self.assertFalse(gui_runtime.provider_uses_gateway())
            session, process, _, gateway = LifecycleChecks().make_session("models")
            process.stdout = StringIO(encode(frame(session.run, "done", {"success": True, "cancelled": False,
                "unknown": False, "counts": {"attempts": 0, "http_success": 0, "captcha_rejections": 0}})))
            run_session(session)
            gateway.start.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows Credential Manager")
    def test_real_credential_manager_round_trip_with_disposable_target(self):
        import ai_provider
        provider = ai_provider.parse(f"https://test-{uuid4().hex}.invalid/v1")
        try:
            self.assertIsNone(ai_provider.read_key(provider))
            ai_provider.save_key(provider, "  sk-round-trip  ")
            self.assertEqual(ai_provider.read_key(provider), "sk-round-trip")
            self.assertTrue(ai_provider.ready(provider))
        finally:
            ai_provider.delete_key(provider)
        self.assertIsNone(ai_provider.read_key(provider))
        ai_provider.delete_key(provider)  # Deleting a missing key is not an error.
        with self.assertRaises(ValueError):
            ai_provider.save_key(provider, "sk with space")

    def test_real_tk_provider_dialog_saves_url_and_key_but_never_writes_the_key_to_files(self):
        import tkinter as tk
        from tkinter import ttk
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest("Tk display unavailable: " + type(error).__name__)
        root.withdraw()
        store = {}
        try:
            with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)), \
                 patch("ai_provider.save_key", lambda provider, key, api=None: store.update({provider.base_url: key.strip()})), \
                 patch("ai_provider.read_key", lambda provider, api=None: store.get(provider.base_url)):
                app = gui.Application(root, tk, ttk, Mock())
                self.assertEqual(str(app.provider_state["text"]), "ChatGPT через ChatMock")
                app.edit_provider()
                controls = app.provider_controls
                controls["kind"].set("openai")
                controls["update"]()
                controls["address"].set("http://api.example.com/v1")
                controls["save"]()
                self.assertIn("https://", controls["error"]["text"])
                controls["address"].set(self.API)
                controls["save"]()
                self.assertIn("ключ", controls["error"]["text"])  # A new API needs a key.
                controls["key"].set("sk-from-dialog")
                controls["save"]()
                self.assertIsNone(app.provider_window)
                self.assertEqual(store, {self.API: "sk-from-dialog"})
                self.assertEqual(app.provider.base_url, self.API)
                self.assertTrue(app.ai_ready)
                self.assertFalse(app.chatgpt_button.winfo_manager())  # ChatGPT login is hidden.
                self.assertIn("ключ сохранён", str(app.provider_state["text"]))
                self.assertEqual(app.model.get(), "")
                text = (gui_profile.profile_dir() / "config.toml").read_text(encoding="utf-8")
                self.assertNotIn("sk-from-dialog", text)
                for path in Path(temp).rglob("*"):
                    if path.is_file():
                        self.assertNotIn("sk-from-dialog", path.read_text(encoding="utf-8", errors="ignore"))
        finally:
            root.destroy()

    def test_free_apis_are_ordinary_external_providers(self):
        import ai_provider
        for api in ai_provider.FREE_APIS:
            with self.subTest(api=api.title):
                provider = ai_provider.parse(api.base_url + "/")
                self.assertEqual(provider, ai_provider.Provider(ai_provider.OPENAI, api.base_url))
                self.assertIs(ai_provider.free_api(provider.base_url), api)
                self.assertTrue(api.key_page.startswith("https://"))
                self.assertTrue(ai_provider.model_endpoint("POST", api.base_url + "/chat/completions", provider))
        self.assertIsNone(ai_provider.free_api(self.API))

    def test_free_apis_list_only_free_chat_models(self):
        import ai_provider

        def ids(base_url, names):
            return ai_provider.model_ids(ai_provider.parse(base_url), [{"id": name} for name in names] + ["junk"])
        self.assertEqual(ids("https://openrouter.ai/api/v1", ["google/gemma-4-31b-it:free", "openai/gpt-5",
                                                              "openrouter/free", "google/lyria-3-pro-preview"]),
                         ["google/gemma-4-31b-it:free", "openrouter/free"])
        self.assertEqual(ids("https://generativelanguage.googleapis.com/v1beta/openai",
                             ["models/gemini-2.5-flash", "models/gemini-embedding-001", "models/imagen-4.0",
                              "models/gemini-2.5-flash-preview-tts"]),
                         ["gemini-2.5-flash"])
        self.assertEqual(ids("https://api.groq.com/openai/v1",
                             ["llama-3.3-70b-versatile", "whisper-large-v3", "meta-llama/llama-guard-4-12b"]),
                         ["llama-3.3-70b-versatile"])
        # Other providers keep every model.
        self.assertEqual(ids(self.API, ["gpt-5", "whisper-1"]), ["gpt-5", "whisper-1"])

    def test_real_tk_provider_dialog_offers_free_api_presets(self):
        import tkinter as tk
        from tkinter import ttk
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest("Tk display unavailable: " + type(error).__name__)
        root.withdraw()
        store = {}
        try:
            with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)), \
                 patch("ai_provider.save_key", lambda provider, key, api=None: store.update({provider.base_url: key.strip()})), \
                 patch("ai_provider.read_key", lambda provider, api=None: store.get(provider.base_url)), \
                 patch("webbrowser.open") as browser:
                app = gui.Application(root, tk, ttk, Mock())
                app.edit_provider()
                controls = app.provider_controls
                controls["kind"].set("openai")
                controls["update"]()
                window = app.provider_window
                buttons = {widget["text"]: widget for widget in self.walk(window) if isinstance(widget, ttk.Button)}
                self.assertEqual(str(buttons["Получить ключ"]["state"]), "disabled")  # api.openai.com is not free.
                buttons["OpenRouter"].invoke()
                self.assertEqual(controls["address"].get(), "https://openrouter.ai/api/v1")
                self.assertEqual(str(buttons["Получить ключ"]["state"]), "normal")
                buttons["Получить ключ"].invoke()
                browser.assert_called_once_with("https://openrouter.ai/settings/keys")
                hint = [widget for widget in self.walk(window)
                        if isinstance(widget, ttk.Label) and "OpenRouter:" in str(widget["text"])]
                self.assertEqual(len(hint), 1)
                controls["key"].set("sk-or-free")
                controls["save"]()
                self.assertIsNone(app.provider_window)
                self.assertEqual(store, {"https://openrouter.ai/api/v1": "sk-or-free"})
                self.assertTrue(app.ai_ready)
        finally:
            root.destroy()

    @staticmethod
    def walk(widget):
        for child in widget.winfo_children():
            yield child
            yield from ProviderChecks.walk(child)


class LifecycleChecks(unittest.TestCase):
    def make_session(self, action="resumes"):
        mutex, gateway = Mock(), Mock()
        gateway.close.return_value = True
        process = Mock()
        process.stdin = StringIO()
        process.poll.return_value = 0
        process.wait.return_value = 0
        session = gui_controller.Session(action, {}, popen=Mock(return_value=process),
            mutex_factory=lambda: mutex, gateway_factory=lambda *_: gateway,
            job_factory=lambda: SimpleNamespace(spawn=lambda command, *, popen, **kw: popen(command, **kw)),
            marker_factory=Mock)
        return session, process, mutex, gateway

    def test_clean_completion_and_gateway_ownership(self):
        session, process, mutex, gateway = self.make_session("models")
        process.stdout = StringIO(encode(frame(session.run, "done", {"success": True, "cancelled": False,
            "unknown": False, "counts": {"attempts": 0, "http_success": 0, "captcha_rejections": 0}})))
        run_session(session)
        self.assertTrue(session.finished.is_set())
        mutex.acquire.assert_called_once()
        mutex.release.assert_called_once()
        gateway.start.assert_called_once()
        gateway.close.assert_called_once_with(success=True)

    def test_eof_without_completion_is_never_success(self):
        session, process, _, gateway = self.make_session()
        process.stdout = StringIO("")
        run_session(session)
        gateway.close.assert_called_once_with(success=False)
        events = list(session.events.queue)
        self.assertFalse(events[-1][1]["success"])
        self.assertIsNone(events[-1][1]["done"])

    def test_busy_shared_mutex_starts_nothing_and_is_reported_as_busy(self):
        session, _, mutex, gateway = self.make_session("hh_login")
        mutex.acquire.side_effect = gui_runtime.RunBusy("busy")
        run_session(session)
        session.popen.assert_not_called()
        gateway.start.assert_not_called()
        events = list(session.events.queue)
        self.assertEqual(events[-1][0], "finished")
        self.assertTrue(events[-1][1]["busy"])
        self.assertFalse(events[-1][1]["success"])
        self.assertIn("другой запуск HH", events[-2][1])

    def test_cancel_before_spawn_cannot_start_new_requests(self):
        session, _, mutex, gateway = self.make_session("models")
        session.cancel()
        run_session(session)
        session.popen.assert_not_called()
        gateway.start.assert_not_called()
        mutex.release.assert_called_once()

    def test_malformed_or_wrong_run_output_cancels(self):
        for output in ("yes\n", encode(frame(uuid4().hex, "done", {}))):
            session, process, _, gateway = self.make_session()
            process.stdout = StringIO(output)
            run_session(session)
            self.assertTrue(session.cancelled.is_set())
            gateway.close.assert_called_once_with(success=False)

    def test_external_gateway_is_never_stopped(self):
        gateway = gui_runtime.Gateway(Mock(), threading.Event())
        with patch("gui_runtime.gateway_ready", return_value=True), patch("gui_runtime.subprocess.Popen") as popen:
            gateway.start()
            self.assertTrue(gateway.close(success=True))
            popen.assert_not_called()
            self.assertIsNone(gateway.process)

    def test_owned_gateway_invalid_gui_auth_cannot_start_or_search_another_profile(self):
        import gui_chatmock_auth
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
            store = gui_chatmock_auth.GUIAuthStore()
            store.home.mkdir(parents=True)
            store.path.write_text("synthetic invalid auth", encoding="utf-8")
            gateway = gui_runtime.Gateway(Mock(), threading.Event())
            with patch("gui_runtime.gateway_ready", return_value=False), \
                 patch("gui_owned_process.owned_job") as job, \
                 patch.object(Path, "open", autospec=True, wraps=Path.open) as opened:
                # A wrapped Path.open is not needed to deserialize credentials;
                # it records the only attempted auth path, then fails closed.
                opened.side_effect = PermissionError("synthetic unreadable GUI auth")
                with self.assertRaises(RuntimeError):
                    gateway.start()
                self.assertEqual([call.args[0] for call in opened.call_args_list], [store.path])
                job.assert_not_called()

    def test_gateway_entry_installs_guard_and_rejects_invalid_auth_before_server_start(self):
        import sys
        server = SimpleNamespace(main=Mock())
        guard = Mock()
        guard.require_auth.side_effect = RuntimeError("No account fallback")
        with patch("gui_chatmock_auth.install", return_value=guard) as install, \
             patch("importlib.metadata.version", return_value="1.40"), \
             patch.dict(sys.modules, {"chatmock": SimpleNamespace(utils=Mock()), "chatmock_server": server}), \
             patch.dict(os.environ, {}):
            with self.assertRaisesRegex(RuntimeError, "No account fallback"):
                gui_runtime.gateway_main()
            install.assert_called_once_with()
            guard.require_auth.assert_called_once_with()
            server.main.assert_not_called()

    def test_failed_owned_gateway_preserves_logs(self):
        with tempfile.TemporaryDirectory() as temp:
            gateway = gui_runtime.Gateway(Mock(), threading.Event())
            log = Path(temp) / "owned.log"
            log.write_text("metadata", encoding="utf-8")
            gateway.logs = [log]
            gateway.process = Mock()
            gateway.process.poll.return_value = None
            self.assertTrue(gateway.close(success=False))
            gateway.process.terminate.assert_called_once()
            self.assertTrue(log.exists())
            gateway.process.poll.return_value = 0
            gateway.close(success=True)
            self.assertFalse(log.exists())

    def test_close_during_review_requests_cancel_not_approval(self):
        app = gui.Application.__new__(gui.Application)
        app.session, app.root, app.dialogs = Mock(), Mock(), Mock()
        app.dialogs.askyesno.return_value = True
        app.stop = Mock()
        app.close()
        app.stop.assert_called_once()
        app.root.destroy.assert_not_called()
        app.session.respond.assert_not_called()


class OwnedJobChecks(unittest.TestCase):
    def api(self):
        import ctypes
        from ctypes import wintypes
        api = SimpleNamespace()
        api.CreateJobObjectW = Mock(return_value=0x123456789)
        api.SetInformationJobObject = Mock(return_value=True)
        api.AssignProcessToJobObject = Mock(return_value=True)
        api.GetCurrentProcess = Mock(return_value=0xABCDEF123)
        api.CloseHandle = Mock(return_value=True)
        def member(_process, _job, output):
            ctypes.cast(output, ctypes.POINTER(wintypes.BOOL)).contents.value = True
            return True
        api.IsProcessInJob = Mock(side_effect=member)
        api.CreateToolhelp32Snapshot = Mock(return_value=101)
        def first(_snapshot, output):
            entry = ctypes.cast(output, ctypes.POINTER(gui_owned_process.ThreadEntry)).contents
            entry.th32OwnerProcessID, entry.th32ThreadID = 123, 456
            return True
        api.Thread32First, api.Thread32Next = Mock(side_effect=first), Mock(return_value=False)
        api.OpenThread, api.ResumeThread = Mock(return_value=102), Mock(return_value=1)
        api.GetProcessIdOfThread = Mock(return_value=123)
        return api

    def process(self):
        process = Mock(pid=123, _handle=0xA123456789)
        process.poll.return_value = None
        process.stdin, process.stdout, process.stderr = StringIO(), StringIO(), None
        return process

    def test_noninherited_gui_membership_precedes_suspended_creation_and_resume(self):
        import ctypes
        api = self.api()
        events = []
        api.AssignProcessToJobObject.side_effect = lambda *_args: events.append("parent-contained") or True
        api.ResumeThread.side_effect = lambda *_args: events.append("resume") or 1
        job = gui_owned_process.OwnedJob(api)
        process = self.process()
        def popen(_command, **options):
            self.assertEqual(options["creationflags"] & 4, 4)
            events.append("create-suspended")
            return process
        self.assertIs(job.spawn(["offline"], popen=popen, creationflags=0x08000000), process)
        self.assertEqual(events, ["parent-contained", "create-suspended", "resume"])
        api.CreateJobObjectW.assert_called_once_with(None, None)
        limits = ctypes.cast(api.SetInformationJobObject.call_args.args[2],
                             ctypes.POINTER(gui_owned_process.ExtendedLimits)).contents
        self.assertEqual(limits.BasicLimitInformation.LimitFlags, 0x2000)
        self.assertEqual(api.IsProcessInJob.call_args.args[:2], (process._handle, job.handle))
        self.assertNotIn(job.handle, [call.args[0] for call in api.CloseHandle.call_args_list])
        process.terminate.assert_not_called()

    def test_parent_job_failure_never_creates_child(self):
        for failure in ("CreateJobObjectW", "SetInformationJobObject", "AssignProcessToJobObject"):
            api = self.api()
            getattr(api, failure).side_effect = None
            getattr(api, failure).return_value = 0
            with self.subTest(failure=failure), self.assertRaises(RuntimeError):
                gui_owned_process.OwnedJob(api)

    def test_unverified_child_is_terminated_waited_and_pipes_closed_without_running(self):
        for failure in ("membership", "snapshot", "ambiguous", "thread", "identity", "resume", "missing_handle"):
            api, process = self.api(), self.process()
            job = gui_owned_process.OwnedJob(api)
            if failure == "membership":
                api.IsProcessInJob.side_effect = None
                api.IsProcessInJob.return_value = False
            elif failure == "snapshot":
                api.CreateToolhelp32Snapshot.return_value = 0
            elif failure == "ambiguous":
                api.Thread32First.side_effect = None
                api.Thread32First.return_value = False
            elif failure == "thread":
                api.OpenThread.return_value = 0
            elif failure == "identity":
                api.GetProcessIdOfThread.return_value = 999
            elif failure == "resume":
                api.ResumeThread.return_value = 0xffffffff
            else:
                process._handle = None
            with self.subTest(failure=failure), self.assertRaises(RuntimeError):
                job.spawn(["offline"], popen=Mock(return_value=process))
            process.terminate.assert_called_once()
            process.wait.assert_called_once()
            self.assertTrue(process.stdin.closed)
            self.assertTrue(process.stdout.closed)
            if failure != "resume":
                api.ResumeThread.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows ctypes signatures")
    def test_native_signatures_preserve_64bit_handles_and_size_t(self):
        import ctypes
        from ctypes import wintypes
        functions = {name: Mock() for name in ("CreateJobObjectW", "SetInformationJobObject", "AssignProcessToJobObject",
            "IsProcessInJob", "GetCurrentProcess", "CloseHandle", "CreateToolhelp32Snapshot", "Thread32First",
            "Thread32Next", "OpenThread", "GetProcessIdOfThread", "ResumeThread")}
        with patch("gui_owned_process.ctypes.WinDLL", return_value=SimpleNamespace(**functions)):
            api = gui_owned_process.windows_api()
        self.assertIs(api.CreateJobObjectW.restype, wintypes.HANDLE)
        self.assertEqual(api.AssignProcessToJobObject.argtypes, (wintypes.HANDLE, wintypes.HANDLE))
        self.assertIs(api.CreateToolhelp32Snapshot.restype, wintypes.HANDLE)
        self.assertEqual(ctypes.sizeof(gui_owned_process.ExtendedLimits), 144 if ctypes.sizeof(ctypes.c_void_p) == 8 else 112)

    @unittest.skipUnless(os.name == "nt", "Windows owned-process lifetime smoke")
    def test_actual_parent_normal_and_abrupt_exit_kill_only_owned_disposable_child(self):
        import ctypes
        from ctypes import wintypes
        import sys
        # Only the disposable helper joins the job, never this test process.
        code = ("import sys,subprocess; sys.path.insert(0," + repr(str(Path(__file__).resolve().parent)) + "); "
                "from gui_owned_process import owned_job; "
                "p=owned_job().spawn([sys.executable,'-B','-c','import time; time.sleep(30)'],"
                "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
                "print(p.pid,flush=True); sys.stdin.readline()")
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.argtypes, api.OpenProcess.restype = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD), wintypes.HANDLE
        api.WaitForSingleObject.argtypes, api.WaitForSingleObject.restype = (wintypes.HANDLE, wintypes.DWORD), wintypes.DWORD
        api.CloseHandle.argtypes, api.CloseHandle.restype = (wintypes.HANDLE,), wintypes.BOOL
        for abrupt in (False, True):
            with self.subTest(abrupt=abrupt):
                external = subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(30)"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    **gui_runtime.process_options())
                parent = subprocess.Popen([sys.executable, "-B", "-c", code], stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **gui_runtime.process_options())
                handle = None
                try:
                    lines = queue.Queue()
                    threading.Thread(target=lambda: lines.put(parent.stdout.readline()), daemon=True).start()
                    line = lines.get(timeout=10)
                    self.assertTrue(line.strip().isdigit(), "Disposable contained child failed to start")
                    handle = api.OpenProcess(0x100000, False, int(line))  # SYNCHRONIZE only.
                    self.assertTrue(handle)
                    if abrupt:
                        parent.terminate()
                    else:
                        parent.stdin.write("exit\n")
                        parent.stdin.flush()
                    parent.wait(timeout=10)
                    self.assertEqual(api.WaitForSingleObject(handle, 10000), 0)
                    self.assertIsNone(external.poll())  # Sibling/external gateway analogue is untouched.
                finally:
                    if parent.poll() is None:
                        parent.terminate()
                        parent.wait(timeout=10)
                    if handle:
                        api.CloseHandle(handle)
                    for stream in (parent.stdin, parent.stdout, parent.stderr):
                        stream.close()
                    if external.poll() is None:
                        external.terminate()
                    external.wait(timeout=10)


class RecoveryChecks(unittest.TestCase):
    def test_dirty_marker_is_private_text_free_and_requires_explicit_fresh_acknowledgement(self):
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
            marker = RecoveryMarker()
            self.assertIsNone(marker.pending())
            marker.begin()
            token = marker.pending()
            self.assertIsNotNone(token)
            self.assertEqual(json.loads(marker.path.read_text()), {"v": 1, "unresolved": True})
            next_run = RecoveryMarker()
            with self.assertRaises(RuntimeError):
                next_run.begin()
            with self.assertRaises(RuntimeError):
                next_run.begin((0, 0, 0))
            next_run.begin(token)
            next_run.complete()
            self.assertIsNone(next_run.pending())

    def test_marker_io_failure_blocks_start_and_malformed_marker_requires_ack(self):
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
            marker = RecoveryMarker()
            marker.path.parent.mkdir(parents=True)
            marker.path.write_text("truncated", encoding="utf-8")
            self.assertIsNotNone(marker.pending())
            with self.assertRaises(RuntimeError):
                marker.begin()
            with patch("gui_recovery.atomic_write", side_effect=OSError), self.assertRaises(OSError):
                marker.begin(marker.pending())

    def test_ui_declining_recovery_cannot_authorize_mutating_launch(self):
        app = gui.Application.__new__(gui.Application)
        app.session, app.status, app.dialogs = None, Mock(), Mock()
        app.dialogs.askyesno.return_value = False
        with tempfile.TemporaryDirectory() as temp, patch("pathlib.Path.home", return_value=Path(temp)):
            RecoveryMarker().begin()
            with patch("gui_controller.Session") as session:
                app.launch("apply")
                session.assert_not_called()
            self.assertIsNotNone(RecoveryMarker().pending())

    def test_controller_marker_failure_precedes_all_child_creation(self):
        mutex, gateway, job, marker = Mock(), Mock(), Mock(), Mock()
        marker.begin.side_effect = OSError("offline marker failure")
        session = gui_controller.Session("apply", {}, mutex_factory=lambda: mutex,
            gateway_factory=lambda *_: gateway, job_factory=Mock(return_value=job), marker_factory=lambda: marker)
        run_session(session)
        job.spawn.assert_not_called()
        gateway.start.assert_not_called()
        mutex.release.assert_called_once()

    def test_controller_clears_marker_only_after_confirmed_success_and_cleanup(self):
        for success, stopped in ((False, True), (True, True), (True, False)):
            fixture = LifecycleChecks()
            session, process, _, gateway = fixture.make_session("apply")
            marker = Mock()
            session.marker_factory = lambda: marker
            gateway.close.return_value = stopped
            process.stdout = StringIO(encode(frame(session.run, "done", {"success": success, "cancelled": False,
                "unknown": False, "counts": {"attempts": 0, "http_success": 0, "captcha_rejections": 0}})))
            run_session(session)
            marker.begin.assert_called_once_with(None)
            self.assertEqual(marker.complete.call_count, int(success and stopped))


class LegacyProfileMigrationTest(unittest.TestCase):
    """Pre-rename PocketNode profiles move once to the new names; nothing is merged or lost."""

    def test_old_folders_move_to_new_names(self):
        import profile_migration
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            for parent, old, _ in profile_migration.FOLDERS:
                (home / parent / old).mkdir(parents=True)
                (home / parent / old / "marker.txt").write_text(parent + old, encoding="utf-8")
            moved = profile_migration.migrate_folders(home)
            self.assertEqual(len(moved), 4)
            for parent, old, new in profile_migration.FOLDERS:
                self.assertFalse((home / parent / old).exists())
                self.assertEqual((home / parent / new / "marker.txt").read_text(encoding="utf-8"), parent + old)
            self.assertEqual(profile_migration.migrate_folders(home), [])

    def test_existing_new_folder_wins_and_old_is_kept(self):
        import profile_migration
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            (home / ".config/pocketnode-hh-gui").mkdir(parents=True)
            (home / ".config/hh-applicant-tool-gui").mkdir(parents=True)
            self.assertEqual(profile_migration.migrate_folders(home), [])
            self.assertTrue((home / ".config/pocketnode-hh-gui").is_dir())

    def test_failed_rename_stops_with_plain_message(self):
        import profile_migration
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            (home / ".config/pocketnode-hh").mkdir(parents=True)
            with patch.object(profile_migration.os, "rename", side_effect=PermissionError("busy")):
                with self.assertRaisesRegex(profile_migration.MigrationError, "Закройте старую версию"):
                    profile_migration.migrate_folders(home)

    def test_gui_profile_uses_new_names(self):
        self.assertEqual(gui_profile.profile_dir().name, "hh-applicant-tool-gui")
        self.assertEqual(gui_profile.state_dir().name, "hh-applicant-tool-gui")
        self.assertEqual(gui_profile.expected_profile().name, "hh-applicant-tool-cli")


if __name__ == "__main__":
    unittest.main()
