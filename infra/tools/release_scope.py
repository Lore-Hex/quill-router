"""Which restricted release, if any, a push to main asks for.

A release token in the title of the pushed commit limits the apply to what
that token's plan check allows (infra-apply.yml, "Apply reviewed plan"). Only
the title counts, meaning the first line of the message. A squash merge copies
every commit's message into the merge commit's body, so a body that only
mentions a token (2026-12-12: "point at it in a [nyte-404-only] release", in
#3430) would otherwise restrict a release that was never meant to be.

Reads EVENT_NAME and HEAD_COMMIT_MESSAGE from the environment, and prints one
NAME=true|false line per token, for $GITHUB_ENV. Anything but a push is
unrestricted.
"""

import os

TOKENS = {
    "nyte-404-only": "NYTE_404_ONLY",
    "webfonts-only": "WEBFONTS_ONLY",
    "standby-wif-only": "STANDBY_WIF_ONLY",
}


def scope(event_name: str, message: str) -> dict[str, bool]:
    # Case-insensitive, as the contains() this replaced was.
    title = message.split("\n", 1)[0].lower() if event_name == "push" else ""
    return {name: f"[{token}]" in title for token, name in TOKENS.items()}


def main() -> None:
    restricted = scope(os.environ.get("EVENT_NAME", ""), os.environ.get("HEAD_COMMIT_MESSAGE", ""))
    for name, on in restricted.items():
        print(f"{name}={'true' if on else 'false'}")


if __name__ == "__main__":
    main()
