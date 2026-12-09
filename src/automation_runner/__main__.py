"""Command line entry point of the container."""

import sys


def main(argv: list[str]) -> int:
    """Run the supervisor, one worker, the readiness check, or a local test."""
    command = argv[0] if argv else "run"
    if command == "ready":
        from automation_runner import config

        return 0 if config.ready_marker().exists() else 1
    if command == "run":
        from automation_runner import supervisor

        return supervisor.main()
    if command == "worker":
        from automation_runner import worker

        return worker.main()
    if command == "test":
        from automation_runner import testing

        return testing.main(argv[1:])
    print(f"unknown command: {command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
