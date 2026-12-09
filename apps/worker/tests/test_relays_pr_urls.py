"""Pull request URLs of the task repository named in free text."""

from argus_worker.relays.pr_urls import pull_requests_of


def test_takes_only_pull_requests_of_the_task_repository_once_each() -> None:
    repo = "https://git.example.test/org/repo.git"
    text = (
        "Opened https://git.example.test/org/repo/pulls/7. Also "
        "(https://git.example.test/org/repo/pulls/7?x=1), "
        "https://git.example.test/org/repo-fork/pulls/8 "
        "https://git.example.test/org/repo/issues/9 "
        "https://evil.test/org/repo/pulls/10 https://git.example.test/org/repo/pull/11/"
    )
    assert pull_requests_of(repo, text) == [
        {"number": 7, "url": "https://git.example.test/org/repo/pulls/7"},
        {"number": 11, "url": "https://git.example.test/org/repo/pull/11"},
    ]
    assert pull_requests_of(None, "https://git.example.test/org/repo/pulls/7") == []


def test_matches_the_owner_and_repository_whatever_their_casing() -> None:
    # The claim carries Argus's lowercase URL; the forge prints the owner's casing.
    assert pull_requests_of(
        "https://github.com/2mundos/argus",
        "Opened https://github.com/2Mundos/argus/pull/255 and "
        "https://github.com/2Mundos/argus-x/pull/3",
    ) == [{"number": 255, "url": "https://github.com/2Mundos/argus/pull/255"}]
