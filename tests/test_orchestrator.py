import threading

from rigsby_server.agent.orchestrator import Orchestrator
from rigsby_core.models.task import TaskStatus
from tests.fakes import AutoUI, FakePhone, ScriptedReasoner, tree


def decision(action, sensitive=False, reason=None, see=True):
    d = {"screen_summary": "screen", "progress": "next", "action": action, "sensitive": sensitive,
         "see_screen_next": see}
    if reason:
        d["sensitive_reason"] = reason
    return d


SHOP = tree(
    {"index": 0, "class": "EditText", "bounds": [0, 0, 1080, 200], "editable": True, "focused": True},
    {"index": 1, "class": "Button", "bounds": [0, 2000, 1080, 2200], "text": "Place order"},
)


def test_open_app_use_case():
    phone = FakePhone()
    reasoner = ScriptedReasoner([
        decision({"type": "launch_app", "app": "Blinkit"}),
        decision({"type": "done", "summary": "Blinkit is open"}),
    ])
    task = Orchestrator(phone, reasoner, AutoUI()).run("open blinkit")
    assert task.status == TaskStatus.COMPLETED
    assert phone.calls == [("launch", "com.grofers.customerapp")]
    # The second prompt shows the first step's outcome.
    assert "launched Blinkit" in reasoner.prompts[1][-1]["text"]


def test_ambiguous_app_is_reported_back():
    phone = FakePhone()
    reasoner = ScriptedReasoner([
        decision({"type": "launch_app", "app": "authenticator"}),
        decision({"type": "ask_user", "question": "Google or Microsoft Authenticator?"}),
        decision({"type": "launch_app", "app": "com.google.android.apps.authenticator2"}),
        decision({"type": "done", "summary": "opened"}),
    ])
    ui = AutoUI(answer="Google")
    task = Orchestrator(phone, reasoner, ui).run("open the authenticator app")
    assert task.status == TaskStatus.COMPLETED
    assert "matches several apps" in reasoner.prompts[1][-1]["text"]
    assert ui.questions and phone.calls == [("launch", "com.google.android.apps.authenticator2")]


def test_declined_purchase_is_not_executed():
    phone = FakePhone(trees=[SHOP])
    reasoner = ScriptedReasoner([
        decision({"type": "tap_element", "element": 1}),  # model forgot to flag it
        decision({"type": "fail", "summary": "user declined"}),
    ])
    ui = AutoUI(approve=False)
    task = Orchestrator(phone, reasoner, ui).run("order a coke")
    assert phone.calls == []
    assert ui.confirmations and "safety check" in ui.confirmations[0][1][0]
    assert task.steps[0].result.ok is False
    assert task.status == TaskStatus.FAILED


def test_approved_purchase_runs():
    phone = FakePhone(trees=[SHOP])
    reasoner = ScriptedReasoner([
        decision({"type": "tap_element", "element": 1}, sensitive=True, reason="places the order"),
        decision({"type": "done", "summary": "ordered"}),
    ])
    task = Orchestrator(phone, reasoner, AutoUI(approve=True)).run("order a coke")
    assert phone.calls == [("tap", 540, 2100)]
    assert task.status == TaskStatus.COMPLETED


def test_image_coordinates_are_scaled_to_device():
    phone = FakePhone(width=1440, height=3200)
    reasoner = ScriptedReasoner([
        decision({"type": "tap", "x": 100, "y": 100}),
        decision({"type": "done", "summary": "ok"}),
    ])
    Orchestrator(phone, reasoner, AutoUI()).run("tap")
    _, x, y = phone.calls[0]
    assert x > 100 and y > 100  # 1440 wide device, smaller image


def test_secure_screen_falls_back_to_tree():
    phone = FakePhone(secure=True, trees=[SHOP])
    reasoner = ScriptedReasoner([
        decision({"type": "wait", "seconds": 1}, see=True),
        decision({"type": "done", "summary": "ok"}),
    ])
    task = Orchestrator(phone, reasoner, AutoUI()).run("look")
    assert task.status == TaskStatus.COMPLETED
    content = reasoner.prompts[1]
    assert len(content) == 1 and "No screenshot available (The current app" in content[0]["text"]


HOME = tree({"index": 0, "class": "TextView", "bounds": [0, 0, 300, 100], "text": "Home"})


def test_open_app_needs_no_screenshots():
    phone = FakePhone(trees=[HOME])
    reasoner = ScriptedReasoner([
        decision({"type": "find_app", "query": "authenticator"}, see=False),
        decision({"type": "launch_app", "app": "com.google.android.apps.authenticator2"}, see=False),
        decision({"type": "done", "summary": "opened"}),
    ])
    task = Orchestrator(phone, reasoner, AutoUI()).run("open the authenticator app")
    assert task.status == TaskStatus.COMPLETED
    assert phone.screenshots == 0
    assert all(block["type"] == "text" for prompt in reasoner.prompts for block in prompt)
    assert "No screenshot this turn" in reasoner.prompts[0][0]["text"]
    history = reasoner.prompts[1][0]["text"]
    assert "Google Authenticator (com.google.android.apps.authenticator2)" in history
    assert "Microsoft Authenticator" in history
    assert phone.calls == [("launch", "com.google.android.apps.authenticator2")]


def test_screenshot_when_requested_or_after_failure():
    phone = FakePhone(trees=[HOME])
    reasoner = ScriptedReasoner([
        decision({"type": "back"}, see=True),                 # model asks to look
        decision({"type": "tap_element", "element": 42}, see=False),  # fails: no such element
        decision({"type": "done", "summary": "ok"}),
    ])
    Orchestrator(phone, reasoner, AutoUI()).run("x")
    images = [any(b["type"] == "image" for b in prompt) for prompt in reasoner.prompts]
    assert images == [False, True, True]


def test_empty_tree_forces_screenshot():
    phone = FakePhone()  # default tree has no elements
    reasoner = ScriptedReasoner([decision({"type": "done", "summary": "ok"})])
    Orchestrator(phone, reasoner, AutoUI()).run("x")
    assert phone.screenshots == 1


def test_always_screenshot_flag():
    phone = FakePhone(trees=[HOME])
    reasoner = ScriptedReasoner([
        decision({"type": "back"}, see=False),
        decision({"type": "done", "summary": "ok"}),
    ])
    Orchestrator(phone, reasoner, AutoUI(), always_screenshot=True).run("x")
    assert phone.screenshots == 2


def test_step_limit_and_repeated_failures():
    phone = FakePhone()
    reasoner = ScriptedReasoner([decision({"type": "tap_element", "element": 99})] * 10)
    task = Orchestrator(phone, reasoner, AutoUI(), max_steps=10, max_consecutive_failures=3).run("x")
    assert task.status == TaskStatus.FAILED and len(task.steps) == 3

    reasoner = ScriptedReasoner([decision({"type": "back"})] * 5)
    task = Orchestrator(FakePhone(), reasoner, AutoUI(), max_steps=5).run("x")
    assert task.status == TaskStatus.STEP_LIMIT


def test_invalid_decision_is_retried():
    reasoner = ScriptedReasoner([
        decision({"type": "teleport"}),
        decision({"type": "done", "summary": "ok"}),
    ])
    task = Orchestrator(FakePhone(), reasoner, AutoUI()).run("x")
    assert task.status == TaskStatus.COMPLETED
    assert "rejected as invalid" in reasoner.prompts[1][-1]["text"]


def test_locked_phone_unlocks_with_pattern_after_approval():
    phone = FakePhone(trees=[HOME], locked_polls=99, pattern_saved=True)
    reasoner = ScriptedReasoner([decision({"type": "done", "summary": "ok"})])
    ui = AutoUI(approve=True)
    task = Orchestrator(phone, reasoner, ui).run("x")
    assert phone.calls == [("unlock",)]
    assert "saved pattern" in ui.confirmations[0][0]
    assert task.status == TaskStatus.COMPLETED
    assert "unlocked with the saved pattern" in reasoner.prompts[0][-1]["text"]


def test_declined_unlock_waits_for_user_then_resumes():
    phone = FakePhone(trees=[HOME], locked_polls=4, pattern_saved=True)
    reasoner = ScriptedReasoner([decision({"type": "done", "summary": "ok"})])
    task = Orchestrator(phone, reasoner, AutoUI(approve=False)).run("x")
    assert ("unlock",) not in phone.calls
    assert task.status == TaskStatus.COMPLETED
    assert "the user unlocked it" in reasoner.prompts[0][-1]["text"]


def test_failed_pattern_unlock_falls_back_to_manual():
    phone = FakePhone(trees=[HOME], locked_polls=5, pattern_saved=True, unlock_works=False)
    reasoner = ScriptedReasoner([decision({"type": "done", "summary": "ok"})])
    task = Orchestrator(phone, reasoner, AutoUI(approve=True)).run("x")
    assert phone.calls.count(("unlock",)) == 1  # never retried
    assert task.status == TaskStatus.COMPLETED


def test_phone_that_stays_locked_fails_task_without_asking_claude():
    phone = FakePhone(trees=[HOME], locked_polls=10_000)
    reasoner = ScriptedReasoner([])
    task = Orchestrator(phone, reasoner, AutoUI()).run("x")
    assert task.status == TaskStatus.FAILED and "stayed locked" in task.summary
    assert reasoner.prompts == []


AUTH_PROMPT = tree({"index": 0, "class": "TextView", "bounds": [0, 0, 500, 100], "text": "Confirm with fingerprint"})
PAID = tree({"index": 0, "class": "TextView", "bounds": [0, 0, 500, 100], "text": "Payment successful"})


class ChangingPhone(FakePhone):
    """Shows an auth prompt until the user 'acts' after a few polls."""
    def __init__(self, acts_after: int):
        super().__init__(trees=[AUTH_PROMPT])
        self.acts_after = acts_after

    def ui_tree(self):
        self.tree_reads += 1
        return PAID if self.tree_reads > self.acts_after else AUTH_PROMPT


def test_wait_for_user_resumes_when_screen_changes():
    phone = ChangingPhone(acts_after=4)
    reasoner = ScriptedReasoner([
        decision({"type": "wait_for_user", "reason": "Approve the payment with your fingerprint"}, see=False),
        decision({"type": "done", "summary": "paid"}),
    ])
    task = Orchestrator(phone, reasoner, AutoUI()).run("x")
    assert task.status == TaskStatus.COMPLETED
    assert task.steps[0].result.ok and "screen changed" in task.steps[0].result.message
    assert "Payment successful" in reasoner.prompts[1][-1]["text"]
    assert phone.calls == []  # Rigsby never touched the prompt


def test_wait_for_user_times_out():
    phone = ChangingPhone(acts_after=10_000)
    reasoner = ScriptedReasoner([
        decision({"type": "wait_for_user", "reason": "Enter the OTP"}),
        decision({"type": "fail", "summary": "user away"}),
    ])
    task = Orchestrator(phone, reasoner, AutoUI()).run("x")
    assert task.steps[0].result.ok is False


AUTHENTICATOR = tree(
    {"index": 0, "class": "TextView", "bounds": [0, 0, 600, 100], "text": "GitHub"},
    {"index": 1, "class": "TextView", "bounds": [0, 100, 600, 200], "text": "Rahul-Baradol"},
    {"index": 2, "class": "TextView", "bounds": [0, 200, 600, 300], "text": "482 913"},
)


def test_app_prompt_is_answered_after_approval():
    phone = FakePhone(trees=[AUTHENTICATOR], pattern_saved=True,
                      app_prompt="com.azure.authenticator", app_prompt_allowed=True)
    reasoner = ScriptedReasoner([decision({"type": "done", "summary": "GitHub (Rahul-Baradol): 482913"})])
    ui = AutoUI(approve=True)
    task = Orchestrator(phone, reasoner, ui).run("get my github code for Rahul-Baradol")
    assert phone.calls == [("unlock", "app_prompt")]
    assert "com.azure.authenticator" in ui.confirmations[0][0]
    assert "answered with the saved pattern" in reasoner.prompts[0][-1]["text"]
    assert task.summary == "GitHub (Rahul-Baradol): 482913"


def test_any_apps_prompt_is_offered_and_needs_a_fingerprint_approval():
    phone = FakePhone(trees=[HOME], pattern_saved=True, app_prompt="com.bank.app", app_prompt_allowed=False)
    reasoner = ScriptedReasoner([decision({"type": "done", "summary": "ok"})])

    class FingerprintUI(AutoUI):
        def confirm(self, action, reasons, biometric=False):
            self.confirmations.append((action, biometric))
            return self.approve

    ui = FingerprintUI(approve=False)
    Orchestrator(phone, reasoner, ui).run("x")
    assert ui.confirmations == [("enter your saved pattern in com.bank.app's unlock prompt", True)]
    assert phone.calls == []  # declined: nothing drawn


def test_declined_app_prompt_is_not_asked_again():
    phone = FakePhone(trees=[HOME], pattern_saved=True,
                      app_prompt="com.azure.authenticator", app_prompt_allowed=True)
    reasoner = ScriptedReasoner([decision({"type": "back"}, see=False), decision({"type": "done", "summary": "ok"})])
    ui = AutoUI(approve=False)
    Orchestrator(phone, reasoner, ui).run("x")
    assert len(ui.confirmations) == 1
    assert ("unlock", "app_prompt") not in phone.calls


class LatePromptPhone(FakePhone):
    """The app's unlock prompt appears only after the step began (as with real apps)."""
    def __init__(self):
        super().__init__(trees=[AUTH_PROMPT], pattern_saved=True, app_prompt_allowed=True)
        self.lock_checks = 0

    def lock_state(self):
        self.lock_checks += 1
        if self.lock_checks == 2 and self.app_prompt is None and ("unlock", "app_prompt") not in self.calls:
            self.app_prompt = "com.azure.authenticator"
        return super().lock_state()

    def ui_tree(self):
        self.tree_reads += 1
        return AUTHENTICATOR if ("unlock", "app_prompt") in self.calls else AUTH_PROMPT


def test_prompt_that_appears_late_is_answered_while_waiting():
    phone = LatePromptPhone()
    reasoner = ScriptedReasoner([
        decision({"type": "wait_for_user", "reason": "Authenticator wants your screen lock"}, see=False),
        decision({"type": "done", "summary": "GitHub (Rahul-Baradol): 482913"}),
    ])
    ui = AutoUI(approve=True)
    task = Orchestrator(phone, reasoner, ui).run("get my github code")
    assert phone.calls == [("unlock", "app_prompt")]
    assert len(ui.confirmations) == 1
    assert task.steps[0].result.ok
    assert "GitHub" in reasoner.prompts[1][-1]["text"]


SELECTION = "Deploy is at 5pm.\nPlease review PR #42 before then."


def test_selected_text_is_typed_exactly_and_shown_on_approval():
    phone = FakePhone(trees=[SHOP])
    reasoner = ScriptedReasoner([
        decision({"type": "type_text", "text": "{{selected_text}}"}, sensitive=True, reason="sends a message"),
        decision({"type": "done", "summary": "sent"}),
    ])
    ui = AutoUI()
    task = Orchestrator(phone, reasoner, ui).run("send this to Ravi on WhatsApp", selected_text=SELECTION)
    assert task.status == TaskStatus.COMPLETED
    assert phone.calls == [("type", SELECTION, False)]
    assert SELECTION.splitlines()[0] in ui.confirmations[0][0]   # the user approves the real text
    first_prompt = reasoner.prompts[0][-1]["text"]
    assert "SELECTED TEXT" in first_prompt and SELECTION in first_prompt


def test_selection_placeholder_inside_a_message():
    phone = FakePhone(trees=[SHOP])
    reasoner = ScriptedReasoner([
        decision({"type": "type_text", "text": "FYI: {{selected_text}}"}),
        decision({"type": "done", "summary": "typed"}),
    ])
    Orchestrator(phone, reasoner, AutoUI()).run("type this with FYI in front", selected_text="hello")
    assert phone.calls == [("type", "FYI: hello", False)]


def test_no_selection_means_no_selection_section_and_placeholder_is_rejected():
    phone = FakePhone(trees=[SHOP])
    reasoner = ScriptedReasoner([
        decision({"type": "type_text", "text": "{{selected_text}}"}),
        decision({"type": "fail", "summary": "nothing was selected"}),
    ])
    task = Orchestrator(phone, reasoner, AutoUI()).run("send this to Ravi")
    assert phone.calls == []
    assert "SELECTED TEXT" not in reasoner.prompts[0][-1]["text"]
    assert "no text was selected" in reasoner.prompts[1][-1]["text"]
    assert task.status == TaskStatus.FAILED


# Moved from the voice tests: how the orchestrator treats a Stop and a spoken objective.

def test_stop_cancels_a_running_task():
    cancel = threading.Event()
    HOME = tree({"index": 0, "class": "TextView", "bounds": [0, 0, 300, 100], "text": "Home"})

    class StoppingReasoner(ScriptedReasoner):
        def decide(self, *a):
            cancel.set()  # user clicks Stop while Claude is thinking
            return super().decide(*a)

    phone = FakePhone(trees=[HOME])
    reasoner = StoppingReasoner([{"screen_summary": "s", "progress": "p", "action": {"type": "back"},
                                  "sensitive": False, "see_screen_next": False}])
    task = Orchestrator(phone, reasoner, AutoUI(), cancel_event=cancel).run("x")
    assert task.status == TaskStatus.CANCELLED
    assert phone.calls == []  # the decided action was not executed


def test_spoken_objective_warns_about_mishearing():
    HOME = tree({"index": 0, "class": "TextView", "bounds": [0, 0, 300, 100], "text": "Home"})
    reasoner = ScriptedReasoner([{"screen_summary": "s", "progress": "p", "action": {"type": "done", "summary": "ok"},
                                  "sensitive": False, "see_screen_next": False}])
    Orchestrator(FakePhone(trees=[HOME]), reasoner, AutoUI()).run("Order one Coca-Cola can unblink it", spoken=True)
    assert "spoken and transcribed" in reasoner.prompts[0][-1]["text"]
