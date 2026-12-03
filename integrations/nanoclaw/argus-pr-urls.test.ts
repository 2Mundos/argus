import { describe, expect, it } from "vitest";
import { pullRequestsOf } from "./argus-pr-urls.js";

describe("pullRequestsOf", () => {
  const repo = "https://git.example.test/org/repo.git";
  it("takes only pull requests of the task repository, once each", () => {
    expect(
      pullRequestsOf(
        repo,
        "Opened https://git.example.test/org/repo/pulls/7. Also (https://git.example.test/org/repo/pulls/7?x=1), " +
          "https://git.example.test/org/repo-fork/pulls/8 https://git.example.test/org/repo/issues/9 " +
          "https://evil.test/org/repo/pulls/10 https://git.example.test/org/repo/pull/11/",
      ),
    ).toEqual([
      { number: 7, url: "https://git.example.test/org/repo/pulls/7" },
      { number: 11, url: "https://git.example.test/org/repo/pull/11" },
    ]);
    expect(pullRequestsOf(undefined, "https://git.example.test/org/repo/pulls/7")).toEqual([]);
  });
  it("matches the owner and repository whatever their casing (2Mundos/argus #255)", () => {
    // The claim carries Argus's lowercase URL; the forge prints the owner's casing.
    expect(
      pullRequestsOf(
        "https://github.com/2mundos/argus",
        "Opened https://github.com/2Mundos/argus/pull/255 and https://github.com/2Mundos/argus-x/pull/3",
      ),
    ).toEqual([{ number: 255, url: "https://github.com/2Mundos/argus/pull/255" }]);
  });
});
