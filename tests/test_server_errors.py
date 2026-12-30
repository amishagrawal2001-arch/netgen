"""What the client says when a server refuses something."""
import pytest

from utils.server_errors import body_reason, login_problem


@pytest.mark.parametrize("body, status, said", [
    ({"error": "insufficient role: this endpoint requires 'operator'"}, 403,
     "Your login may not do this. It needs the role 'operator'."),       # a server before 0.5.435
    ({"error": "insufficient role"}, 403, "Your login may not do this."),
    ({"error": "No such port"}, 404, "No such port"),
    ("<html>", 502, "the server returned HTTP 502"),
])
def test_the_reason_of_a_refusal(body, status, said):
    assert body_reason(body, status) == said


def test_what_to_do_about_a_missing_login_or_a_low_role():
    assert "Enter its token in Server > Add TGEN Chassis" in login_problem(401, "Missing token")
    assert login_problem(403, "It needs the role 'admin'.") == "It needs the role 'admin'."
    assert login_problem(403) == "Your login may not do this."
