"""MQTT topic and filter rules."""


def is_valid_filter(topic_filter: str) -> bool:
    """Tell whether a string is a well-formed MQTT topic filter."""
    if not topic_filter or "\0" in topic_filter:
        return False
    levels = topic_filter.split("/")
    for index, level in enumerate(levels):
        if "#" in level and (level != "#" or index != len(levels) - 1):
            return False
        if "+" in level and level != "+":
            return False
    return True


def is_valid_topic(topic: str) -> bool:
    """Tell whether a routine can publish to a topic."""
    return bool(topic) and not topic.startswith("$") and not any(c in topic for c in "+#\0")


def covers(granted: str, requested: str) -> bool:
    """Tell whether every topic of `requested` is also a topic of `granted`.

    A topic name is a filter without wildcards, so this also matches topics.
    """
    outer = granted.split("/")
    inner = requested.split("/")
    for index, level in enumerate(outer):
        if level == "#":
            return True
        if index >= len(inner):
            return False
        if level == "+":
            if inner[index] == "#":
                return False
        elif level != inner[index]:
            return False
    return len(inner) == len(outer)


def matches(topic_filter: str, topic: str) -> bool:
    """Tell whether a message on `topic` belongs to `topic_filter`."""
    # A leading wildcard does not match a topic that starts with `$`.
    if topic.startswith("$") and topic_filter[:1] in ("+", "#"):
        return False
    return covers(topic_filter, topic)
