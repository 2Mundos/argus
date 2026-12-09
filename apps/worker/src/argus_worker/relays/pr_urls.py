"""Pull request URLs of a repository named in free text (also used by delivery)."""

import re

_URL = re.compile(r"https?://[^\s\"'<>)\]\\]+")
_PR = re.compile(r"^(.*)/pulls?/(\d+)$")


def pull_requests_of(repository: str | None, text: str) -> list[dict[str, int | str]]:
    """Pull requests of `repository` named in `text`, as pr_opened data (the URL without
    query), in order of first appearance.

    Host, owner and repository compare case-insensitively, as the forges and Argus treat
    them: the claim's URL is lowercase, while the forge prints the owner's own casing.
    """
    if not repository:
        return []
    base = re.sub(r"(\.git)?/*$", "", repository).lower()
    found: dict[str, dict[str, int | str]] = {}
    for m in _URL.finditer(text):
        bare = re.sub(r"[?#].*$", "", m.group(0), flags=re.DOTALL)
        bare = re.sub(r"[.,;:]+$", "", bare)
        bare = re.sub(r"/+$", "", bare)
        pr = _PR.match(bare)
        if not pr or pr.group(1).lower() != base:
            continue
        number = int(pr.group(2))
        if 1 <= number <= 2**53 - 1:
            found[bare] = {"number": number, "url": bare}
    return list(found.values())
