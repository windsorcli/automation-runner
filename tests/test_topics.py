import pytest

from automation_runner import topics


@pytest.mark.parametrize(
    ("granted", "requested", "expected"),
    [
        ("a/b", "a/b", True),
        ("a/b", "a/c", False),
        ("a/#", "a", True),
        ("a/#", "a/b/c", True),
        ("a/#", "a/+/c", True),
        ("a/+", "a/b", True),
        ("a/+", "a/+", True),
        ("a/+", "a/#", False),
        ("a/+", "a", False),
        ("a/+", "a/b/c", False),
        ("a/b", "a/+", False),
        ("a/b", "a", False),
        ("a", "a/b", False),
        ("a//b", "a//b", True),
        ("a/+/b", "a//b", True),
        ("A/b", "a/b", False),
    ],
)
def test_covers(granted: str, requested: str, expected: bool) -> None:
    assert topics.covers(granted, requested) is expected


def test_leading_wildcard_does_not_match_system_topics() -> None:
    assert not topics.matches("+/x", "$SYS/x")


@pytest.mark.parametrize("topic_filter", ["", "a/#/b", "a#", "a+/b"])
def test_bad_filters(topic_filter: str) -> None:
    assert not topics.is_valid_filter(topic_filter)


@pytest.mark.parametrize("topic", ["", "a/+", "a/#", "$SYS/a"])
def test_bad_publish_topics(topic: str) -> None:
    assert not topics.is_valid_topic(topic)
