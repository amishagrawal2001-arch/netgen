"""A session with a port in the old spelling, "TG 0 - ens1f0np0"."""
import pytest

pytest.importorskip("PyQt5")
from tests.ui_stream_ports import run  # noqa: E402


def test_all_streams_of_a_port_are_under_one_key():
    """The server looked for a port 'TG 0 - ens1f0np0' when Apply sent that."""
    out = run("""
loaded = {key: [s["name"] for s in l] for key, l in w.streams.items()}; unsaved = w._has_unsaved_work()
add(lambda d: (ipv4(d), d.port_input.setText("TG 0 - ens1f1np1")))
edit("s3", lambda d: d.port_input.setText("TG 0 - ens1f1np1"))
select("s1"); w.copy_selected_stream(); left("TG 0 - ens1f1np1"); w.paste_stream_to_interface()
now = {key: [s["name"] for s in l] for key, l in w.streams.items()}
left("TG 0"); T.selectAll(); w.start_stream(); pump(.2); LOG.clear(); w.apply_stream(); pump(.3)
say(loaded=loaded, unsaved=unsaved, now=now, sent=sorted(body["port"] for _, _, body in asked("restart")))
""", """
STREAMS["TG 0 - ens1f0np0"] = [stream("s1", "a")]
STREAMS["TG 0 - Port: ens1f0np0"] = [stream("s2", "b"), stream("s3", "c")]
STREAMS["TG 0 - ens1f1np1"] = [stream("s4", "d")]; write_session()
""")
    one, two = "TG 0 - Port: ens1f0np0", "TG 0 - Port: ens1f1np1"
    assert {key: sorted(names) for key, names in out["loaded"].items()} == {
        one: ["a", "b", "c"], two: ["d"]}
    assert not out["unsaved"]
    assert {key: sorted(names) for key, names in out["now"].items()} == {
        one: ["a", "b"], two: ["Stream_1", "a", "c", "d"]}
    assert out["sent"] == [one, two]
