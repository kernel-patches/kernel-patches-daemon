# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the BSD-style license found in the
# LICENSE file in the root directory of this source tree.


import email
import email.parser
import email.policy
import os
import random
import re
import shutil
import tempfile
import unittest
from dataclasses import dataclass, field
from datetime import datetime
from email.message import EmailMessage
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Set
from unittest.mock import AsyncMock, MagicMock, patch

import git
from aioresponses import aioresponses
from freezegun import freeze_time
from git.exc import GitCommandError
from github import GithubException, UnknownObjectException
from kernel_patches_daemon.branch_worker import (
    _is_branch_changed,
    _is_outdated_pr,
    _series_already_applied,
    ALREADY_MERGED_LOOKBACK,
    BRANCH_TTL,
    BranchWorker,
    build_email,
    build_email_body_context,
    ci_results_email_recipients,
    create_color_labels,
    email_matches_any,
    EmailBodyContext,
    furnish_ci_email_body,
    get_ci_base,
    MERGE_CONFLICT_LABEL,
    parse_pr_ref,
    prs_for_the_same_series,
    reply_email_recipients,
    same_series_different_target,
    send_pr_comment_email,
    StatusLabelSuffixes,
    temporary_patch_file,
    UPSTREAM_REMOTE_NAME,
)
from kernel_patches_daemon.config import (
    EmailConfig,
    PRCommentsForwardingConfig,
    SERIES_ID_SEPARATOR,
    SERIES_TARGET_SEPARATOR,
)
from kernel_patches_daemon.github_logs import DefaultGithubLogExtractor
from kernel_patches_daemon.patchwork import Series, Subject
from kernel_patches_daemon.status import Status
from munch import Munch, munchify
from tests.common.patchwork_mock import (
    DEFAULT_TEST_RESPONSES,
    get_default_pw_client,
    init_pw_responses,
    PatchworkMock,
)
from tests.common.utils import load_test_data, read_fixture, read_test_data_file

TEST_REPO = "repo"
TEST_REPO_URL = f"https://user:pass@127.0.0.1/org/{TEST_REPO}"
TEST_REPO_BRANCH = "test_branch"
TEST_REPO_PR_BASE_BRANCH = "test_branch_base"
TEST_UPSTREAM_REPO_URL = "https://127.0.0.2:0/upstream_org/upstream_repo"
TEST_UPSTREAM_BRANCH = "test_upstream_branch"
TEST_CI_REPO = "ci-repo"
TEST_CI_REPO_URL = f"https://user:pass@127.0.0.1/ci-org/{TEST_CI_REPO}"
TEST_CI_BRANCH = "test_ci_branch"
TEST_BASE_DIRECTORY = "/repos"
TEST_BRANCH = "test-branch"
TEST_CONFIG: Dict[str, Any] = {
    "version": 2,
    "project": "test",
    "pw_url": "pw",
    "pw_search_patterns": "pw-search-pattern",
    "pw_lookback": 5,
    "branches": {
        TEST_BRANCH: {
            "repo": TEST_REPO,
            "github_oauth_token": "test-oauth-token",
            "upstream": TEST_UPSTREAM_REPO_URL,
            "ci_repo": TEST_CI_REPO,
            "ci_branch": TEST_CI_BRANCH,
        }
    },
    "tag_to_branch_mapping": [],
}
TEST_LABELS_CFG = {
    "changes-requested": "2a76af",
    "merge-conflict": "e85506",
    "RFC": "f2e318",
    "new": "c2e0c6",
}
SERIES_DATA: Dict[str, Any] = {
    "id": 0,
    "name": "foo",
    "date": "2010-07-20T01:00:00",
    "patches": [
        {
            "msgid": "patch1-msgid@localhost",
        }
    ],
    "cover_letter": None,
    "version": 0,
    "url": "https://example.com",
    "web_url": "https://example.com",
    "submitter": {"email": "a-user@example.com"},
    "mbox": "https://example.com",
}


class BranchWorkerMock(BranchWorker):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        presets = {
            "patchwork": MagicMock(),
            "labels_cfg": TEST_LABELS_CFG,
            "repo_branch": TEST_REPO_BRANCH,
            "repo_url": TEST_REPO_URL,
            "github_oauth_token": "random_gh_oauth_token",
            "upstream_url": TEST_UPSTREAM_REPO_URL,
            "upstream_branch": TEST_UPSTREAM_BRANCH,
            "ci_repo_url": TEST_CI_REPO_URL,
            "ci_branch": TEST_CI_BRANCH,
            "log_extractor": DefaultGithubLogExtractor(),
            "base_directory": TEST_BASE_DIRECTORY,
        }
        presets.update(kwargs)

        super().__init__(*args, **presets)


def get_default_bw_client() -> BranchWorkerMock:
    return BranchWorkerMock()


class TestBranchWorker(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = patch("kernel_patches_daemon.github_connector.Github")
        self._gh_mock = patcher.start()
        self.addCleanup(patcher.stop)
        # avoid local git commands
        patcher = patch("kernel_patches_daemon.branch_worker.git.Repo")
        self._git_repo_mock = patcher.start()
        self.addCleanup(patcher.stop)
        self.enterContext(patch("kernel_patches_daemon.branch_worker.git.Git"))

        self._bw = BranchWorkerMock()

    async def asyncSetUp(self) -> None:
        # Patchwork client
        self._pw = get_default_pw_client()
        self.addAsyncCleanup(self._pw.close)

    def test_fetch_repo_branch(self) -> None:
        """
        Fetch master fetches upstream repo, the CI repo, and check out the right branch.
        """
        with patch.object(BranchWorker, "fetch_repo") as fr:
            # pyrefly: ignore  # implicit-import
            git_mock = unittest.mock.Mock()
            fr.return_value = git_mock
            self._bw.fetch_repo_branch()
            self.assertEqual(fr.call_count, 2)
            # We pull the repo with the right branch.
            self.assertEqual(fr.mock_calls[0].args[1], TEST_REPO_URL)
            self.assertEqual(fr.mock_calls[0].args[2], TEST_REPO_BRANCH)
            # Same for the CI repo.
            self.assertEqual(fr.mock_calls[1].args[1], TEST_CI_REPO_URL)
            self.assertEqual(fr.mock_calls[1].args[2], TEST_CI_BRANCH)
            # We check out the right branch.
            self.assertEqual(git_mock.mock_calls[0].args[0], f"origin/{TEST_CI_BRANCH}")

    def test_get_pulls(self) -> None:
        """
        When getting PR from GH some bookkeeping is done like checking relevancy of PR and state.
        """

        @dataclass
        class PR:
            state: str = "open"
            relevant: bool = True
            # Generate a random title... abuse Mock for this
            title: MagicMock = field(default_factory=MagicMock)

        @dataclass
        class TestCase:
            name: str
            prs: List[PR]
            added_pr_delta: int = 0
            relevant_prs_delta: int = 0

        test_cases = [
            TestCase(
                name="All open PRs, all relevant PRs",
                prs=[PR(), PR(), PR()],
                added_pr_delta=0,
                relevant_prs_delta=0,
            ),
            # Not supposed to happen, but we currently filter out non-opened PR regardless of the query to GH already doing that.
            TestCase(
                name="One non-opened, all relevant PRs",
                prs=[PR(), PR(state="invalid"), PR()],
                added_pr_delta=1,
                relevant_prs_delta=0,
            ),
            TestCase(
                name="All open PRs, one non-relevant PR",
                prs=[PR(), PR(relevant=False), PR()],
                added_pr_delta=0,
                relevant_prs_delta=1,
            ),
            # Not supposed to happen, but we currently filter out non-opened PR regardless of the query to GH already doing that.
            TestCase(
                name="One non-opened and non-relevant PR",
                prs=[PR(), PR(relevant=False, state="invalid"), PR()],
                added_pr_delta=1,
                relevant_prs_delta=1,
            ),
            # Not supposed to happen, but we currently filter out non-opened PR regardless of the query to GH already doing that.
            TestCase(
                name="One non-opened PR, one non-relevant PR",
                prs=[PR(), PR(relevant=False), PR(state="invalid"), PR()],
                added_pr_delta=1,
                relevant_prs_delta=1,
            ),
        ]

        for case in test_cases:
            with self.subTest(msg=case.name):
                # pyrefly: ignore  # missing-attribute
                self._bw.repo.get_pulls.reset_mock()
                # pyrefly: ignore  # missing-attribute
                self._bw.repo.get_pulls.return_value = case.prs
                with (
                    patch.object(BranchWorker, "add_pr") as ap,
                    patch.object(BranchWorker, "_is_relevant_pr") as rp,
                ):
                    # set is_relevant return values
                    rp.side_effect = [pr.relevant for pr in case.prs]

                    self._bw.get_pulls()
                    # We get pull requests from upstream repo through Github API, only looking for opened PR against our branch of interest.
                    # pyrefly: ignore  # missing-attribute
                    self._bw.repo.get_pulls.assert_called_once_with(
                        state="open", base=TEST_REPO_PR_BASE_BRANCH
                    )
                    # For each PR, we check that they are relevant
                    self.assertEqual(len(case.prs), rp.call_count)
                    # and only store the relevant ones
                    self.assertEqual(
                        len(case.prs) - len(self._bw.prs), case.relevant_prs_delta
                    )
                    # We only call add_pr for open PRs
                    self.assertEqual(len(case.prs) - ap.call_count, case.added_pr_delta)

    def test_do_sync_create_remote(self) -> None:
        """
        When syncing, if the remote does not exist in repo_local, create it.
        """

        # A fake remote
        @dataclass
        class R:
            name: str

        with patch.object(self._bw, "repo_local") as lr:
            lr.remotes = [
                R("a"),
                R("b"),
                R("c"),
            ]
            self._bw.do_sync()
            lr.create_remote.assert_called_once_with(
                UPSTREAM_REMOTE_NAME, TEST_UPSTREAM_REPO_URL
            )

            lr.delete_remote.assert_not_called()
            # After having created the remote, we access it.
            lr.remote.assert_called_once_with(UPSTREAM_REMOTE_NAME)

    def test_do_sync_recreate_remote_when_changed(self) -> None:
        """
        When syncing, if the remote exist in repo_local but is not tracking the
        right URL, delete and recreate it.
        """

        # A fake remote
        @dataclass
        class R:
            name: str

        with patch.object(self._bw, "repo_local") as lr:
            lr.remote.return_value = MagicMock(urls=["1", "2", "3"])
            lr.remotes = [
                R("a"),
                R("b"),
                R(UPSTREAM_REMOTE_NAME),
                R("c"),
            ]

            self._bw.do_sync()
            lr.create_remote.assert_called_once_with(
                UPSTREAM_REMOTE_NAME, TEST_UPSTREAM_REPO_URL
            )

            lr.delete_remote.assert_called_once_with(UPSTREAM_REMOTE_NAME)
            # We access the remote twice.
            self.assertEqual(2, lr.remote.call_count)
            lr.remote.assert_called_with(UPSTREAM_REMOTE_NAME)

    def test_do_sync_no_remote_modification(self) -> None:
        """
        If the remote is set correctly, we don't modify it.
        """

        # A fake remote
        @dataclass
        class R:
            name: str

        with patch.object(self._bw, "repo_local") as lr:
            lr.remote.return_value = MagicMock(urls=[self._bw.upstream_url])
            lr.remotes = [
                R("a"),
                R(UPSTREAM_REMOTE_NAME),
                R("b"),
            ]

            self._bw.do_sync()
            lr.create_remote.assert_not_called()
            lr.delete_remote.assert_not_called()
            # We access the remote twice.
            self.assertEqual(2, lr.remote.call_count)
            lr.remote.assert_called_with(UPSTREAM_REMOTE_NAME)

    def test_do_sync_reset_repo(self) -> None:
        with (
            patch.object(self._bw, "repo_local") as lr,
            patch("kernel_patches_daemon.branch_worker._reset_repo") as rr,
        ):
            # Create a mock suitable to mock a git.RemoteReference
            remote_ref = "a/b/c/d"
            m = MagicMock()
            # pyrefly: ignore  # missing-attribute
            m.__str__.return_value = remote_ref
            lr.remote.return_value.refs = MagicMock(**{TEST_UPSTREAM_BRANCH: m})
            self._bw.do_sync()

            # the repo is reset
            rr.assert_called_once()
            # and pushed from upstream_url to downstream
            lr.git.push.assert_called_once_with(
                "--force",
                "origin",
                f"{remote_ref}:refs/heads/{TEST_REPO_BRANCH}",
                kill_after_timeout=300,
            )

    def test_relevant_pr(self) -> None:
        """
        Test to validate the combination of what make a PR relevant/irrelevant.
        """

        user_login = "foo"

        # Set our user login name
        self._bw.user_or_org = user_login
        self._bw.user_login = user_login

        def make_munch(
            user: str = user_login,
            head_user: str = user_login,
            base_user: str = user_login,
            base_ref: str = TEST_REPO_PR_BASE_BRANCH,
            state: str = "open",
        ) -> Munch:
            """Helper to make a Munch that can be consumed as a PR (e.g accessing nested attributes)"""
            # pyrefly: ignore  # bad-return
            return munchify(
                {
                    "user": {"login": user},
                    "head": {"user": {"login": head_user}},
                    "base": {"user": {"login": base_user}, "ref": base_ref},
                    "state": state,
                },
            )

        @dataclass
        class TestCase:
            name: str
            pr: Munch
            relevant: bool

        test_cases = [
            TestCase(
                name="Relevant PR",
                pr=make_munch(),
                relevant=True,
            ),
            TestCase(
                name="Wrong user",
                pr=make_munch(user="bar"),
                relevant=False,
            ),
            TestCase(
                name="Wrong head user",
                pr=make_munch(head_user="bar"),
                relevant=False,
            ),
            TestCase(
                name="Wrong base user",
                pr=make_munch(base_user="bar"),
                relevant=False,
            ),
            TestCase(
                name="Wrong head and base user",
                pr=make_munch(head_user="bar", base_user="bar"),
                relevant=False,
            ),
            TestCase(
                name="Wrong base ref",
                pr=make_munch(base_ref="some other base ref"),
                relevant=False,
            ),
            TestCase(
                name="Wrong state",
                pr=make_munch(state="some other state"),
                relevant=False,
            ),
        ]

        for case in test_cases:
            with self.subTest(msg=case.name):
                # pyre-fixme: Incompatible parameter type [6]: In call `BranchWorker._is_relevant_pr`,
                # for 1st positional argument, expected `PullRequest` but got `Munch`.
                # pyrefly: ignore  # bad-argument-type
                self.assertEqual(self._bw._is_relevant_pr(case.pr), case.relevant)

    def test_fetch_repo_path_doesnt_exist_full_sync(self) -> None:
        """When the repo does not exist yet, a full sync is performed."""
        fetch_params = ["somepath", "giturl", "branch"]
        with (
            patch.object(self._bw, "full_sync") as fr,
            patch("kernel_patches_daemon.branch_worker.os.path.exists") as exists,
        ):
            # path does not exists
            exists.return_value = False
            self._bw.fetch_repo(*fetch_params)
            fr.assert_called_once_with(*fetch_params)

    def test_fetch_repo_path_exists_no_full_sync(self) -> None:
        """If the repo already exist, we don't perform a full sync."""
        fetch_params = ["somepath", "giturl", "branch"]
        with (
            patch.object(self._bw, "full_sync") as fr,
            patch("kernel_patches_daemon.branch_worker.os.path.exists") as exists,
        ):
            # path does exists
            exists.return_value = True
            self._bw.fetch_repo(*fetch_params)
            fr.assert_not_called()

    def test_fetch_repo_path_exists_git_exception(self) -> None:
        """When the repo exists but we hit a git command exception, we fallback on full sync."""
        fetch_params = ["somepath", "giturl", "branch"]
        with (
            patch.object(self._bw, "full_sync") as fr,
            patch("kernel_patches_daemon.branch_worker.os.path.exists") as exists,
        ):
            # path does exists
            exists.return_value = True
            self._git_repo_mock.init.return_value.git.fetch.side_effect = (
                GitCommandError(command="foo bar")
            )
            self._bw.fetch_repo(*fetch_params)
            fr.assert_called_once_with(*fetch_params)

    def test_expire_branches(self) -> None:
        """Only the branch that matches pattern and is expired should be deleted"""
        not_expired_time = datetime.fromtimestamp(3 * BRANCH_TTL)
        expired_time = datetime.fromtimestamp(BRANCH_TTL)

        @dataclass
        class PR:
            state: str = "closed"
            updated_at: datetime = not_expired_time

        @dataclass
        class TestCase:
            name: str
            branches: list
            all_prs: list = field(default_factory=list)
            # args and return PR for self.filter_closed_pr(branch)
            fcp_called_branches: list = field(default_factory=list)
            fcp_return_prs: list = field(default_factory=list)
            # args for self.delete_branch(branch)
            deleted_branches: list = field(default_factory=list)

        test_cases = [
            TestCase(
                name="A branch in all PR, even if supposedly expired, is not deleted.",
                branches=["test1", "test2"],
                all_prs=["test1", "test2"],
                # no filter_closed_pr call, no delete_branch call
            ),
            TestCase(
                name="A branch fetch pattern: expired should be deleted, not expired should not be deleted.",
                branches=[
                    f"series{SERIES_ID_SEPARATOR}111111{SERIES_TARGET_SEPARATOR}{self._bw.repo_branch}",
                    f"series{SERIES_ID_SEPARATOR}222222{SERIES_TARGET_SEPARATOR}{self._bw.repo_branch}",
                ],
                fcp_called_branches=[
                    f"series{SERIES_ID_SEPARATOR}111111{SERIES_TARGET_SEPARATOR}{self._bw.repo_branch}",
                    f"series{SERIES_ID_SEPARATOR}222222{SERIES_TARGET_SEPARATOR}{self._bw.repo_branch}",
                ],
                fcp_return_prs=[PR(updated_at=expired_time), PR()],
                deleted_branches=[
                    f"series{SERIES_ID_SEPARATOR}111111{SERIES_TARGET_SEPARATOR}{self._bw.repo_branch}"
                ],
                # filter_closed_prs for both "test1=>repo_branch", "test2=>repo_branch"
                # only delete "test1=>repo_branch"
            ),
            TestCase(
                name="A branch that does not match the expected branch pattern, even if supposedly expired, is not deleted",
                branches=["test1", "test2"],
                # no filter_closed_pr call, no delete_branch call
            ),
            TestCase(
                name="A branch that belongs to self.repo_branch, even if supposedly expired, is not deleted",
                branches=[self._bw.repo_branch],
                # no filter_closed_pr call, no delete_branch call
            ),
        ]

        for case in test_cases:
            with self.subTest(msg=case.name):
                # pyrefly: ignore  # bad-assignment
                self._bw.branches = case.branches
                self._bw.all_prs = {p: {} for p in case.all_prs}
                with (
                    patch.object(self._bw, "filter_closed_pr") as fcp,
                    patch.object(self._bw, "delete_branch") as db,
                    freeze_time(not_expired_time),
                ):
                    fcp.side_effect = case.fcp_return_prs
                    self._bw.expire_branches()
                    # check fcp and db are called with proper counts
                    self.assertEqual(len(case.fcp_called_branches), fcp.call_count)
                    self.assertEqual(len(case.deleted_branches), db.call_count)
                    # check args for each fcp called
                    self.assertEqual(
                        [x.args[0] for x in fcp.mock_calls], case.fcp_called_branches
                    )
                    # check args for each db called
                    self.assertEqual(
                        [x.args[0] for x in db.mock_calls], case.deleted_branches
                    )

    def test_filter_closed_pr(self) -> None:
        """Filter the most recent one closed PR per head from all closed PRs"""
        base_time = 10000
        base_datetime = datetime.fromtimestamp(base_time)

        def make_munch(
            head_ref: str = "test",
            state: str = "closed",
            updated_at: datetime = base_datetime,
            title: str = "title",
        ) -> Munch:
            """Helper to make a Munch that can be consumed as a PR (e.g accessing nested attributes)"""
            # pyrefly: ignore  # bad-return
            return munchify(
                {
                    "head": {"ref": head_ref},
                    "state": state,
                    "updated_at": updated_at,
                    "title": title,
                }
            )

        @dataclass
        class TestCase:
            name: str
            closed_prs: List[Munch]
            branch: str
            return_pr: Munch

        test_cases = [
            TestCase(
                name="No PR should be returned",
                closed_prs=[
                    make_munch(head_ref="branch1"),
                    make_munch(head_ref="branch2"),
                ],
                branch="branch3",
                return_pr=make_munch(head_ref="None"),
            ),
            TestCase(
                name="PR with correct head should be returned",
                closed_prs=[
                    make_munch(head_ref="branch1", title="branch1"),
                    make_munch(head_ref="branch2", title="branch2"),
                ],
                branch="branch1",
                return_pr=make_munch(head_ref="branch1", title="branch1"),
            ),
            TestCase(
                name="The most recent one should be returned",
                closed_prs=[
                    make_munch(head_ref="branch1", title="branch1_old_pr"),
                    make_munch(
                        head_ref="branch1",
                        updated_at=datetime.fromtimestamp(base_time + 100),
                        title="branch1_recent_pr",
                    ),
                    make_munch(
                        head_ref="branch1",
                        updated_at=datetime.fromtimestamp(base_time + 50),
                        title="branch1_intermediary_pr",
                    ),
                ],
                branch="branch1",
                return_pr=make_munch(
                    head_ref="branch1",
                    updated_at=datetime.fromtimestamp(base_time + 100),
                    title="branch1_recent_pr",
                ),
            ),
        ]

        for case in test_cases:
            with self.subTest(msg=case.name):
                with patch.object(self._bw, "closed_prs") as cp:
                    cp.return_value = case.closed_prs
                    return_pr = self._bw.filter_closed_pr(case.branch)
                    if not return_pr:
                        self.assertEqual("None", case.return_pr.head.ref)
                    else:
                        self.assertEqual(return_pr.title, case.return_pr.title)

    def test_delete_branches(self) -> None:
        """Delete a branch with correct calls and args"""
        branch_deleted = "branch"
        with patch.object(self._bw.repo, "get_git_ref") as ggr:
            self._bw.delete_branch(branch_deleted)
            ggr.assert_called_once_with(f"heads/{branch_deleted}")
            ggr.return_value.delete.assert_called_once()

    def test_pr_for_series_branch_open_pr(self) -> None:
        mybranch = "mybranch"
        sentinel = random.random()
        self._bw.all_prs[mybranch] = {}
        self._bw.all_prs[mybranch][TEST_REPO_PR_BASE_BRANCH] = [sentinel]
        pr = self._bw._pr_for_series_branch(mybranch)
        self.assertEqual(sentinel, pr)

    @aioresponses()
    async def test_pr_for_series_branch_no_pr(self, m: aioresponses) -> None:
        """
        Handling of series which is not in our PR cache (self.prs, self.all_prs empty)
        and for which we do not have an active remote branch (self.branches)
        Repro for T147351415
        """
        init_pw_responses(m, DEFAULT_TEST_RESPONSES)
        # Replace our BranchWorker PW instance by the mocked one.
        self._bw.patchwork = self._pw
        # Replace our BranchWorker repo instance by our gh_mock
        self._bw.repo = self._gh_mock

        series = Series(self._pw, {**SERIES_DATA, "name": "foo"})
        mybranch = await self._bw.subject_to_branch(Subject(series.subject, self._pw))
        pr = self._bw._pr_for_series_branch(mybranch)

        # branch is not an active remote branch, we look up for existing PRs
        # and do not find any.
        self.assertTrue(self._gh_mock.method_calls)
        self.assertIsNone(pr)

    def test_pr_for_series_branch_closed_pr(self) -> None:
        # Replace our BranchWorker repo instance by our gh_mock
        self._bw.repo = self._gh_mock
        mybranch = f"series/9=>{TEST_REPO_BRANCH}"
        mymunch = munchify(
            {
                "head": {"ref": mybranch},
                "state": "closed",
                "updated_at": "2010-07-19T00:00:00",
                "title": "title",
            }
        )
        self._gh_mock.get_pulls.return_value = [
            mymunch,
        ]

        pr = self._bw._pr_for_series_branch(mybranch)

        self.assertTrue(self._gh_mock.method_calls)
        self.assertIsNotNone(pr)
        self.assertEqual(pr, mymunch)

    async def _sync_labels(self, tags, labels, remove_error=None) -> MagicMock:
        series = MagicMock(version=2)
        series.visible_tags = AsyncMock(return_value=tags)
        pr = MagicMock(state="open", labels=[SimpleNamespace(name=n) for n in labels])
        pr.remove_from_labels.side_effect = remove_error
        with patch.object(self._bw, "_pr_for_series_branch", return_value=pr):
            await self._bw._comment_series_pr(series, branch_name="mybranch")
        return pr

    async def test_comment_series_pr_labels(self) -> None:
        br = TEST_REPO_BRANCH
        for labels, tags, removed, added in (
            # Others' labels and CI labels stay, stale series state labels go
            (
                ["V2", "new", MERGE_CONFLICT_LABEL, "ai-review", "V2-ci-pass"],
                {"V2", "rfc"},
                {"new", MERGE_CONFLICT_LABEL},
                {"rfc", br},
            ),
            (["V2", "new", br, "ai-review"], {"V2", "new"}, set(), set()),
            (["V2", "needs-ack", br], {"V2", "new"}, {"needs-ack"}, {"new"}),
        ):
            with self.subTest(labels=labels):
                pr = await self._sync_labels(tags, labels)
                self.assertEqual(
                    {c.args[0] for c in pr.remove_from_labels.call_args_list}, removed
                )
                self.assertEqual(
                    {n for c in pr.add_to_labels.call_args_list for n in c.args}, added
                )

    async def test_comment_series_pr_label_already_removed(self) -> None:
        error = UnknownObjectException(404, None, None)
        pr = await self._sync_labels(
            {"V2", "new"}, ["V2", "rfc", TEST_REPO_BRANCH], error
        )
        pr.add_to_labels.assert_called_once_with("new")


class TestSupportFunctions(unittest.TestCase):
    def test_temporary_patch_file(self) -> None:
        content = b"test content"
        with temporary_patch_file(content) as tmp_file:
            self.assertEqual(content, tmp_file.read())

    def test_create_color_labels(self) -> None:
        with self.subTest("new"):
            repo_mock = MagicMock()
            create_color_labels({"label": "00000"}, repo_mock)

            repo_mock.get_labels.return_value = []
            repo_mock.create_label.assert_called_once_with(name="label", color="00000")

        with self.subTest("existing_update"):
            repo_label_mock = MagicMock()
            repo_label_mock.name = "label"
            repo_label_mock.color = "00001"

            repo_mock = MagicMock()
            repo_mock.get_labels.return_value = [repo_label_mock]

            create_color_labels({"label": "00000"}, repo_mock)

            repo_mock.create_label.assert_not_called()
            repo_label_mock.edit.assert_called_once_with(name="label", color="00000")

        with self.subTest("existing_skip"):
            repo_label_mock = MagicMock()
            repo_label_mock.name = "label"
            repo_label_mock.color = "00000"

            repo_mock = MagicMock()
            repo_mock.get_labels.return_value = [repo_label_mock]

            create_color_labels({"label": "00000"}, repo_mock)

            repo_mock.create_label.assert_not_called()
            repo_label_mock.edit.assert_not_called()

        with self.subTest("existing_case_mismatch"):
            repo_label_mock = MagicMock()
            repo_label_mock.name = "LabeL"
            repo_label_mock.color = "00001"

            repo_mock = MagicMock()
            repo_mock.get_labels.return_value = [repo_label_mock]

            create_color_labels({"laBel": "00000"}, repo_mock)

            repo_mock.create_label.assert_not_called()
            repo_label_mock.edit.assert_called_once_with(name="label", color="00000")

    def test_same_series_different_target(self) -> None:
        with self.subTest("same_series_different_target"):
            self.assertTrue(
                same_series_different_target(
                    "series/1=>target", "series/1=>other_target"
                )
            )

        with self.subTest("different_series_same_target"):
            self.assertFalse(
                same_series_different_target("series/1=>target", "series/2=>target")
            )

        with self.subTest("different_series_different_target"):
            self.assertFalse(
                same_series_different_target(
                    "series/1=>target", "series/2=>other_target"
                )
            )

    def test_prs_for_the_same_series(self) -> None:
        def create_mock_pr(title: Optional[str], head_ref: str) -> MagicMock:
            pr = MagicMock()
            pr.title = title
            pr.head.ref = head_ref
            return pr

        with self.subTest("same_title_different_series"):
            # Title match should return True regardless of series
            pr1 = create_mock_pr("Fix memory leak", "series/123=>main")
            pr2 = create_mock_pr("Fix memory leak", "series/456=>bpf-next")
            self.assertTrue(prs_for_the_same_series(pr1, pr2))

        with self.subTest("different_title_same_series_different_target"):
            # Same series, different target should return True regardless of title
            pr1 = create_mock_pr("Fix memory leak", "series/123=>main")
            pr2 = create_mock_pr("Different title", "series/123=>bpf-next")
            self.assertTrue(prs_for_the_same_series(pr1, pr2))

        with self.subTest("different_title_different_series"):
            # No match
            pr1 = create_mock_pr("Fix memory leak", "series/123=>main")
            pr2 = create_mock_pr("Different title", "series/456=>main")
            self.assertFalse(prs_for_the_same_series(pr1, pr2))

        with self.subTest("none_vs_string_title"):
            # None vs string title should not match
            pr1 = create_mock_pr(None, "series/123=>main")
            pr2 = create_mock_pr("Fix memory leak", "series/456=>bpf-next")
            self.assertFalse(prs_for_the_same_series(pr1, pr2))

        with self.subTest("malformed_refs_no_match"):
            # Malformed refs with different titles should return False
            pr1 = create_mock_pr("Fix memory leak", "invalid-ref-format")
            pr2 = create_mock_pr("Different title", "also-invalid")
            self.assertFalse(prs_for_the_same_series(pr1, pr2))

    def test_is_outdated_pr(self) -> None:
        def create_mock_pr(
            last_modified: Optional[str], head_sha: Optional[str] = "abc123"
        ) -> MagicMock:
            pr = MagicMock()
            pr.head.sha = head_sha
            commit = MagicMock()
            commit.stats.last_modified = last_modified
            pr.base.repo.get_commit.return_value = commit
            return pr

        # Freeze "now" so the ages below are deterministic (TTL is 7 days).
        with freeze_time("2024-01-30 00:00:00"):
            with self.subTest("recent_head_commit_not_outdated"):
                # HEAD commit modified 1 day ago -> not outdated. Crucially, we
                # fetch the HEAD commit by SHA and never paginate get_commits(),
                # whose 250-commit cap made us wrongly age PRs with >250 commits.
                pr = create_mock_pr("Mon, 29 Jan 2024 00:00:00 GMT")
                self.assertFalse(_is_outdated_pr(pr))
                pr.base.repo.get_commit.assert_called_once_with("abc123")
                pr.get_commits.assert_not_called()

            with self.subTest("old_head_commit_outdated"):
                # HEAD commit modified 10 days ago -> outdated (older than TTL).
                pr = create_mock_pr("Sat, 20 Jan 2024 00:00:00 GMT")
                self.assertTrue(_is_outdated_pr(pr))
                pr.get_commits.assert_not_called()

            with self.subTest("head_commit_age_exactly_ttl_not_outdated"):
                # Exactly PULL_REQUEST_TTL (7 days) old. The comparison is strict
                # (`age > TTL`), so the boundary is NOT outdated; this pins the
                # operator against an accidental flip to `>=`.
                pr = create_mock_pr("Tue, 23 Jan 2024 00:00:00 GMT")
                self.assertFalse(_is_outdated_pr(pr))

            with self.subTest("stale_250th_commit_ignored_uses_head"):
                # Directly reproduce the bug: for a PR with >250 commits,
                # get_commits() is capped at 250 (oldest-first), so its "last"
                # entry is a stale old commit while the true HEAD is fresh. The
                # fix must judge the PR by HEAD, not by that stale entry. Against
                # the old implementation this asserts False->True and fails
                # cleanly, so it is a genuine regression guard.
                pr = create_mock_pr("Mon, 29 Jan 2024 00:00:00 GMT")
                stale_commit = MagicMock()
                stale_commit.stats.last_modified = "Wed, 03 Jan 2024 00:00:00 GMT"
                capped = MagicMock()
                capped.totalCount = 250
                capped.__getitem__.return_value = stale_commit
                pr.get_commits.return_value = capped
                self.assertFalse(_is_outdated_pr(pr))

            with self.subTest("unresolvable_head_commit_not_outdated"):
                # If the HEAD commit cannot be fetched (deleted branch, gc'd
                # commit, or a force-push racing the open-PR snapshot), keep the
                # PR rather than close one we cannot assess.
                pr = create_mock_pr("Mon, 29 Jan 2024 00:00:00 GMT")
                pr.base.repo.get_commit.side_effect = GithubException(404, None, None)
                self.assertFalse(_is_outdated_pr(pr))

            with self.subTest("missing_head_sha_not_outdated"):
                # Defensive: a PR whose HEAD SHA is absent is not assessed.
                pr = create_mock_pr("Sat, 20 Jan 2024 00:00:00 GMT", head_sha=None)
                self.assertFalse(_is_outdated_pr(pr))
                pr.base.repo.get_commit.assert_not_called()

            with self.subTest("missing_last_modified_not_outdated"):
                pr = create_mock_pr(None)
                self.assertFalse(_is_outdated_pr(pr))

            with self.subTest("missing_head_not_outdated"):
                # Defensive: a PR with no head part at all is not assessed.
                pr = create_mock_pr("Sat, 20 Jan 2024 00:00:00 GMT")
                pr.head = None
                self.assertFalse(_is_outdated_pr(pr))
                pr.base.repo.get_commit.assert_not_called()


class TestGitSeriesAlreadyApplied(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.repo = git.Repo.init(self.tmp_dir)

        # Create a file in the repository
        with open(self.tmp_dir + "/file.txt", "w") as f:
            f.write("Hello, world!")

        # So that test cases know they have at least 100 values to pick from
        self.assertGreaterEqual(ALREADY_MERGED_LOOKBACK, 100)

        # Add some dummy commits.
        # Note despite file.txt not changing, this still creates commits.
        for i in range(1, 2 * ALREADY_MERGED_LOOKBACK + 1):
            self.repo.index.add(["file.txt"])
            self.repo.index.commit(f"Commit {i}\n\nThis commit body should never match")

    def tearDown(self):
        shutil.rmtree(self.tmp_dir)

    async def asyncSetUp(self):
        # Patchwork client
        self._pw = get_default_pw_client()
        self.addAsyncCleanup(self._pw.close)

    async def _get_series(self, m: aioresponses, summaries: List[str]) -> Series:
        """
        Given a list of commit summaries, return a `Series` that
        contains such commits.
        """
        data = {
            "https://127.0.0.1/api/1.1/series/42/": {
                "id": 42,
                "name": "[a/b] this series is *NOT* closed!",
                "date": "2010-07-20T01:00:00",
                "patches": [{"id": i} for i in range(len(summaries))],
                "cover_letter": {"name": "[tag] cover letter name"},
                "version": 4,
                "url": "https://example.com",
                "web_url": "https://example.com",
                "submitter": {"email": "a-user@example.com"},
                "mbox": "https://example.com",
            },
            **{
                f"https://127.0.0.1/api/1.1/patches/{i}/": {
                    "id": i,
                    "project": {"id": "1234"},
                    "delegate": {"id": "12345"},
                    "archived": False,
                    "state": "new",
                    "name": summaries[i],
                }
                for i in range(len(summaries))
            },
        }

        init_pw_responses(m, data)
        series = await self._pw.get_series_by_id(42)

        return series

    @aioresponses()
    async def test_applied_all(self, m: aioresponses):
        in_1 = ALREADY_MERGED_LOOKBACK + 33
        in_2 = ALREADY_MERGED_LOOKBACK + 34
        series = await self._get_series(m, [f"Commit {in_1}", f"[tag] Commit {in_2}"])
        self.assertTrue(await _series_already_applied(self.repo, series, "HEAD"))

    @aioresponses()
    async def test_applied_none_newer(self, m: aioresponses):
        out_1 = ALREADY_MERGED_LOOKBACK * 2 + 2
        out_2 = ALREADY_MERGED_LOOKBACK * 2 + 3
        series = await self._get_series(
            m, [f"[some tags]Commit {out_1}", f"[tag] Commit {out_2}"]
        )
        self.assertFalse(await _series_already_applied(self.repo, series, "HEAD"))

    @aioresponses()
    async def test_applied_none_older(self, m: aioresponses):
        series = await self._get_series(m, ["[some tags]Commit 33", "[tag] Commit 34"])
        self.assertFalse(await _series_already_applied(self.repo, series, "HEAD"))

    @aioresponses()
    async def test_applied_some(self, m: aioresponses):
        inside = ALREADY_MERGED_LOOKBACK + 55
        out = ALREADY_MERGED_LOOKBACK * 3
        series = await self._get_series(m, [f"Commit {inside}", f"Commit {out}"])
        self.assertTrue(await _series_already_applied(self.repo, series, "HEAD"))

    @aioresponses()
    async def test_applied_all_case_insensitive(self, m: aioresponses):
        in_1 = ALREADY_MERGED_LOOKBACK + 33
        in_2 = ALREADY_MERGED_LOOKBACK + 34
        series = await self._get_series(m, [f"commit {in_1}", f"[tag] COMMIT {in_2}"])
        self.assertTrue(await _series_already_applied(self.repo, series, "HEAD"))


class TestBranchChanged(unittest.TestCase):
    SINGLE_COMMIT_CHANGE_MESSAGE = "single commit change\n"

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.repo = git.Repo.init(self.tmp_dir)

        # So git-commit --amend doesn't error about missing configs in CI
        self.repo.git.config("user.name", "test")
        self.repo.git.config("user.email", "test@test.com")

        # Create a file in the repository
        with open(self.tmp_dir + "/file.txt", "w") as f:
            f.write("Hello, world!\n")

        # Create initial commit on master
        self.repo.index.add(["file.txt"])
        self.repo.index.commit("Initial commit\n")

        # Create new branch for single commit change
        self.repo.create_head("single_commit_change", commit="master").checkout()
        with open(f"{self.tmp_dir}/file.txt", "a") as f:
            f.write("line 1\n")
            f.write("line 2\n")
        self.repo.index.add(["file.txt"])
        self.repo.index.commit(self.SINGLE_COMMIT_CHANGE_MESSAGE)

        # Create branch for a different single commit change
        self.repo.create_head(
            "different_single_commit_change", commit="master"
        ).checkout()
        with open(f"{self.tmp_dir}/file.txt", "a") as f:
            f.write("built different\n")
        self.repo.index.add(["file.txt"])
        self.repo.index.commit("different single commit change\n")

        # Create duplicate branch for single commit change but with different SHA
        self.repo.create_head(
            "single_commit_change_clone", commit="single_commit_change"
        ).checkout()
        self.repo.git.commit("--amend", "--no-edit")

        # Create branch to do same change but in two commits
        self.repo.create_head("two_commit_change", commit="master").checkout()
        for i in range(2):
            with open(f"{self.tmp_dir}/file.txt", "a") as f:
                f.write(f"line {i + 1}\n")
            self.repo.index.add(["file.txt"])
            self.repo.index.commit("split change, part {i+1}\n")

        # Create branch to do same change but in two commits with same duplicate
        self.repo.create_head(
            "two_commit_change_with_same_msg", commit="master"
        ).checkout()
        for i in range(2):
            with open(f"{self.tmp_dir}/file.txt", "a") as f:
                f.write(f"line {i + 1}\n")
            self.repo.index.add(["file.txt"])
            self.repo.index.commit(self.SINGLE_COMMIT_CHANGE_MESSAGE)

        self.repo.heads.master.checkout()

    def tearDown(self):
        shutil.rmtree(self.tmp_dir)

    def test_different_change(self):
        self.assertTrue(
            _is_branch_changed(
                self.repo,
                "master",
                "single_commit_change",
                "different_single_commit_change",
            )
        )

    def test_duplicate_change(self):
        self.assertFalse(
            _is_branch_changed(
                self.repo,
                "master",
                "single_commit_change",
                "single_commit_change",
            )
        )
        self.assertFalse(
            _is_branch_changed(
                self.repo,
                "master",
                "two_commit_change",
                "two_commit_change",
            )
        )
        self.assertFalse(
            _is_branch_changed(
                self.repo,
                "master",
                "two_commit_change_with_same_msg",
                "two_commit_change_with_same_msg",
            )
        )
        self.assertFalse(
            _is_branch_changed(
                self.repo,
                "master",
                "single_commit_change_clone",
                "single_commit_change_clone",
            )
        )
        self.assertFalse(
            _is_branch_changed(
                self.repo,
                "master",
                "single_commit_change",
                "single_commit_change_clone",
            )
        )

    def test_split_change(self):
        # Double check that there are no source changes
        self.repo.heads.single_commit_change.checkout()
        self.assertFalse(self.repo.git.diff("two_commit_change"))

        # But the varying number of commits triggers a change detection
        self.assertTrue(
            _is_branch_changed(
                self.repo,
                "master",
                "single_commit_change",
                "two_commit_change",
            )
        )

    def test_split_duplicate_message_change(self):
        # Double check that there are no source changes
        self.repo.heads.single_commit_change.checkout()
        self.assertFalse(self.repo.git.diff("two_commit_change_with_same_msg"))

        self.assertTrue(
            _is_branch_changed(
                self.repo,
                "master",
                "single_commit_change",
                "two_commit_change_with_same_msg",
            )
        )


class TestEmailNotificationBody(unittest.TestCase):
    # Always show full diff on string match failures
    maxDiff = None

    def setUp(self):
        self.email_config = EmailConfig.from_json(
            {
                "host": "smtp.example.com",
                "user": "user",
                "from": "from@example.com",
                "pass": "pass",
            }
        )

    def test_email_body_success(self):
        expected = read_fixture("test_email_body_success.golden")

        ctx = EmailBodyContext(
            status=Status.SUCCESS,
            submission_name="[bpf] Successfull patchset",
            patchwork_url="https://patchwork.com/success",
            github_url="https://github.com/success",
            inline_logs="",
        )
        body = furnish_ci_email_body(self.email_config, ctx)

        self.assertEqual(expected, body)

    def test_email_body_failure(self):
        inline_logs = read_fixture("test_inline_email_text_multiple.golden")
        expected = read_fixture("test_email_body_failure.golden")

        ctx = EmailBodyContext(
            status=Status.FAILURE,
            submission_name="[bpf] Failing patchset",
            patchwork_url="https://patchwork.com/failure",
            github_url="https://github.com/failure",
            inline_logs=inline_logs,
            clone_url="https://github.com/org/repo.git",
            head_sha="0123456789abcdef0123456789abcdef01234567",
        )
        body = furnish_ci_email_body(self.email_config, ctx)

        self.assertEqual(expected, body)

    def test_email_body_conflict(self):
        expected = read_fixture("test_email_body_conflict.golden")

        ctx = EmailBodyContext(
            status=Status.CONFLICT,
            submission_name="[bpf-next] Conflicting patchset",
            patchwork_url="https://patchwork.com/conflict",
            github_url="https://github.com/conflict",
            inline_logs="",
        )
        body = furnish_ci_email_body(self.email_config, ctx)

        self.assertEqual(expected, body)

    def test_email_body_custom_contact(self):
        self.email_config.contact_name = "Example Kernel CI team"
        self.email_config.contact_email = "kernel-ci@example.com"
        ctx = EmailBodyContext(
            status=Status.SUCCESS,
            submission_name="[bpf] Successful patchset",
            patchwork_url="https://patchwork.com/success",
            github_url="https://github.com/success",
            inline_logs="",
        )

        body = furnish_ci_email_body(self.email_config, ctx)

        self.assertIn(
            "please reach out to the Example Kernel CI team at\n"
            "kernel-ci@example.com.",
            body,
        )
        self.assertNotIn("Meta Kernel CI team", body)

    def test_email_body_context_patchwork_url(self):
        web_url = "https://patchwork.example.com/series/1/"
        data = {**SERIES_DATA, "web_url": web_url, "patches": [{"name": "foo"}]}
        series = Series(MagicMock(), data)

        ctx = build_email_body_context(
            MagicMock(), MagicMock(), Status.SUCCESS, series, ""
        )

        self.assertEqual(web_url, ctx.patchwork_url)


class TestEmailNotifyOn(unittest.IsolatedAsyncioTestCase):
    """Tests for notify_on status filtering in evaluate_ci_result()."""

    def setUp(self) -> None:
        patcher = patch("kernel_patches_daemon.github_connector.Github")
        self._gh_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def _make_email_config(self, notify_on):
        return EmailConfig(
            smtp_host="smtp.example.com",
            smtp_port=465,
            smtp_user="user",
            smtp_from="from@example.com",
            smtp_pass="pass",
            smtp_to=[],
            smtp_cc=[],
            smtp_http_proxy=None,
            submitter_allowlist=[],
            ignore_allowlist=False,
            pr_comments_forwarding=None,
            email_ignore_workflows=[],
            notify_on=notify_on,
        )

    async def _evaluate(self, notify_on, status) -> bool:
        """Run evaluate_ci_result and return whether an email was sent."""
        bw = BranchWorkerMock(email=self._make_email_config(notify_on))
        bw.log_extractor = MagicMock()
        bw.log_extractor.extract_failed_logs = AsyncMock(return_value=[])
        bw.log_extractor.generate_inline_email_text = MagicMock(return_value="")

        pr = MagicMock()
        pr.labels = []
        series = Series(get_default_pw_client(), SERIES_DATA)

        with (
            patch(
                "kernel_patches_daemon.branch_worker.send_ci_results_email",
                new_callable=AsyncMock,
            ) as send_mock,
            patch(
                "kernel_patches_daemon.branch_worker.get_ci_email_subject",
                new_callable=AsyncMock,
                return_value="subject",
            ),
            patch(
                "kernel_patches_daemon.branch_worker.build_email_body_context",
                return_value=None,
            ),
            patch(
                "kernel_patches_daemon.branch_worker.furnish_ci_email_body",
                return_value="body",
            ),
        ):
            await bw.evaluate_ci_result(status, series, pr, [])

        # The pass/fail label is always managed, regardless of notify_on.
        pr.add_to_labels.assert_called_once()
        return send_mock.called

    async def test_failure_only_sends_for_failure(self):
        self.assertTrue(await self._evaluate({Status.FAILURE}, Status.FAILURE))

    async def test_no_label_when_email_subject_fails(self):
        """The label marks the email as sent, so a failure before it adds none."""
        bw = BranchWorkerMock(email=self._make_email_config({Status.FAILURE}))
        pr = MagicMock(labels=[])
        series = Series(get_default_pw_client(), SERIES_DATA)
        with (
            patch(
                "kernel_patches_daemon.branch_worker.get_ci_email_subject",
                new_callable=AsyncMock,
                side_effect=RuntimeError("Patchwork is down"),
            ),
            self.assertRaises(RuntimeError),
        ):
            await bw.evaluate_ci_result(Status.FAILURE, series, pr, [])
        pr.add_to_labels.assert_not_called()

    async def test_failure_only_skips_success_and_conflict(self):
        self.assertFalse(await self._evaluate({Status.FAILURE}, Status.SUCCESS))
        self.assertFalse(await self._evaluate({Status.FAILURE}, Status.CONFLICT))

    async def test_conflict_only_sends_only_for_conflict(self):
        self.assertTrue(await self._evaluate({Status.CONFLICT}, Status.CONFLICT))
        self.assertFalse(await self._evaluate({Status.CONFLICT}, Status.FAILURE))

    async def test_default_all_statuses_send(self):
        notify_on = {Status.SUCCESS, Status.FAILURE, Status.CONFLICT}
        for status in (Status.SUCCESS, Status.FAILURE, Status.CONFLICT):
            with self.subTest(status=status):
                self.assertTrue(await self._evaluate(notify_on, status))

    async def test_empty_notify_on_never_sends(self):
        for status in (Status.SUCCESS, Status.FAILURE, Status.CONFLICT):
            with self.subTest(status=status):
                self.assertFalse(await self._evaluate(set(), status))

    async def _comment_series_pr_labels(
        self,
        notify_on: Optional[Set[Status]],
        has_merge_conflict: bool,
        existing_labels: List[str],
    ) -> Set[str]:
        """Run _comment_series_pr() and return the labels the PR ends up with."""
        email = (
            self._make_email_config(notify_on) if notify_on is not None else MagicMock()
        )
        bw = BranchWorkerMock(email=email)
        if notify_on is None:
            bw.email_config = None

        series = MagicMock(version=1)
        series.visible_tags = AsyncMock(return_value=set())

        pr = MagicMock(state="open")
        pr.labels = [SimpleNamespace(name=name) for name in existing_labels]
        with patch.object(bw, "_pr_for_series_branch", return_value=pr):
            await bw._comment_series_pr(
                series,
                "branch",
                has_merge_conflict=has_merge_conflict,
            )

        removed = {call.args[0] for call in pr.remove_from_labels.call_args_list}
        added = {name for call in pr.add_to_labels.call_args_list for name in call.args}
        return (set(existing_labels) - removed) | added

    async def test_failure_label_dropped_on_merge_conflict_transition(self):
        fail_label = StatusLabelSuffixes.FAIL.to_label(1)

        for has_merge_conflict, existing_labels in (
            (True, [fail_label]),
            (False, [fail_label, MERGE_CONFLICT_LABEL]),
        ):
            with self.subTest(has_merge_conflict=has_merge_conflict):
                labels = await self._comment_series_pr_labels(
                    {Status.CONFLICT}, has_merge_conflict, existing_labels
                )
                self.assertNotIn(fail_label, labels)

    async def test_failure_label_kept_when_statuses_not_distinguished(self):
        """Default configs treat failure and conflict alike, so keep the label."""
        fail_label = StatusLabelSuffixes.FAIL.to_label(1)
        notify_on_sets = [
            {Status.SUCCESS, Status.FAILURE, Status.CONFLICT},
            {Status.FAILURE, Status.CONFLICT},
            {Status.SUCCESS},
            set(),
            # No email configuration at all: nothing is ever sent.
            None,
        ]

        for notify_on in notify_on_sets:
            for has_merge_conflict, existing_labels in (
                (True, [fail_label]),
                (False, [fail_label, MERGE_CONFLICT_LABEL]),
            ):
                with self.subTest(
                    notify_on=notify_on, has_merge_conflict=has_merge_conflict
                ):
                    labels = await self._comment_series_pr_labels(
                        notify_on, has_merge_conflict, existing_labels
                    )
                    self.assertIn(fail_label, labels)

    async def test_failure_label_kept_without_merge_conflict_transition(self):
        fail_label = StatusLabelSuffixes.FAIL.to_label(1)

        for has_merge_conflict, existing_labels in (
            (False, [fail_label]),
            (True, [fail_label, MERGE_CONFLICT_LABEL]),
        ):
            with self.subTest(has_merge_conflict=has_merge_conflict):
                labels = await self._comment_series_pr_labels(
                    {Status.CONFLICT}, has_merge_conflict, existing_labels
                )
                self.assertIn(fail_label, labels)


class TestEmailNotification(unittest.TestCase):
    # Fully expand all diffs
    maxDiff = None

    BOUNDARY = "================asdf"

    def test_allowlist_non_regex(self):
        allowlist = [
            re.compile("asdf@gmail.com"),
            re.compile("some.email@domain.xyz"),
        ]

        cases = [
            ("asdf@gmail.com", True),
            ("zzz@gmail.com", False),
            # No partial matches allows
            ("asdf@gmail.com.xyz", False),
            ("leading-asdf@gmail.com", False),
            ("some.email@domain.xyz", True),
            # False positives are allowed - this is a rollout mechanism
            ("somezemail@domain.xyz", True),
        ]

        for email, expected in cases:
            with self.subTest(msg=email):
                result = email_matches_any(email, allowlist)
                self.assertEqual(result, expected)

    def test_allowlist_regex_match(self):
        allowlist = [
            re.compile(r"^[a-gA-G].*"),
            re.compile(r"some.email@domain.xyz"),
        ]

        cases = [
            ("asdf@gmail.com", True),
            ("Asdf@gmail.com", True),
            ("gsdf@gmail.com", True),
            ("Gsdf@gmail.com", True),
            ("zzz@gmail.com", False),
            ("Zzz@gmail.com", False),
            ("some.email@domain.xyz", True),
        ]

        for email, expected in cases:
            with self.subTest(msg=email):
                result = email_matches_any(email, allowlist)
                self.assertEqual(result, expected)

    def test_email_submitter_in_allowlist(self):
        pw = get_default_pw_client()
        series = Series(pw, SERIES_DATA)
        config = EmailConfig(
            smtp_host="mail.example.com",
            smtp_port=465,
            smtp_user="bot-bpf-ci",
            smtp_from="bot+bpf-ci@example.com",
            smtp_to=["email1-to@example.com", "email2-to@example.com"],
            smtp_cc=["email1-cc@example.com", "email2-cc@example.com"],
            smtp_pass="super-secret-is-king",
            smtp_http_proxy="http://example.com:8080",
            submitter_allowlist=[
                re.compile("a-user@example.com"),
            ],
            ignore_allowlist=False,
            pr_comments_forwarding=None,
            email_ignore_workflows=[],
        )
        expected_cmd = [
            "curl",
            "--max-time",
            "60",
            "--silent",
            "--show-error",
            "--ssl-reqd",
            "smtps://mail.example.com",
            "--mail-from",
            "bot+bpf-ci@example.com",
            "--user",
            f"bot-bpf-ci:super-secret-is-king",
            "--crlf",
            "--upload-file",
            "-",
            "--mail-rcpt",
            "email1-to@example.com",
            "--mail-rcpt",
            "email2-to@example.com",
            "--mail-rcpt",
            "a-user@example.com",
            "--mail-rcpt",
            "email1-cc@example.com",
            "--mail-rcpt",
            "email2-cc@example.com",
            "--proxy",
            "http://example.com:8080",
        ]
        expected_email = read_fixture("test_email_submitter_in_allowlist.golden")

        to_list, cc_list = ci_results_email_recipients(config, series)
        in_reply_to = get_ci_base(series)["msgid"]
        cmd, email = build_email(
            config,
            to_list,
            cc_list,
            "[PATCH bpf] my subject",
            "my-id",
            "body body body",
            boundary=self.BOUNDARY,
            in_reply_to=in_reply_to,
        )
        self.assertEqual(expected_cmd, cmd)
        self.assertEqual(expected_email, email)

    def test_email_submitter_not_in_allowlist(self):
        pw = get_default_pw_client()
        series = Series(pw, SERIES_DATA)
        config = EmailConfig(
            smtp_host="mail.example.com",
            smtp_port=465,
            smtp_user="bot-bpf-ci",
            smtp_from="bot+bpf-ci@example.com",
            smtp_to=["email1-to@example.com", "email2-to@example.com"],
            smtp_cc=["email1-cc@example.com", "email2-cc@example.com"],
            smtp_pass="super-secret-is-king",
            smtp_http_proxy="http://example.com:8080",
            submitter_allowlist=[
                re.compile("email1-allow@example.com"),
                re.compile("email2-allow@example.com"),
            ],
            ignore_allowlist=False,
            pr_comments_forwarding=None,
            email_ignore_workflows=[],
        )
        expected_cmd = [
            "curl",
            "--max-time",
            "60",
            "--silent",
            "--show-error",
            "--ssl-reqd",
            "smtps://mail.example.com",
            "--mail-from",
            "bot+bpf-ci@example.com",
            "--user",
            f"bot-bpf-ci:super-secret-is-king",
            "--crlf",
            "--upload-file",
            "-",
            "--mail-rcpt",
            "email1-to@example.com",
            "--mail-rcpt",
            "email2-to@example.com",
            "--mail-rcpt",
            "email1-cc@example.com",
            "--mail-rcpt",
            "email2-cc@example.com",
            "--proxy",
            "http://example.com:8080",
        ]
        expected_email = read_fixture("test_email_submitter_not_in_allowlist.golden")

        to_list, cc_list = ci_results_email_recipients(config, series)
        in_reply_to = get_ci_base(series)["msgid"]
        cmd, email = build_email(
            config,
            to_list,
            cc_list,
            "my subject",
            "my-id",
            "body body",
            boundary=self.BOUNDARY,
            in_reply_to=in_reply_to,
        )
        self.assertEqual(expected_cmd, cmd)
        self.assertEqual(expected_email, email)

    def test_email_submitter_not_in_allowlist_and_allowlist_disabled(self):
        pw = get_default_pw_client()
        series = Series(pw, SERIES_DATA)
        config = EmailConfig(
            smtp_host="mail.example.com",
            smtp_port=465,
            smtp_user="bot-bpf-ci",
            smtp_from="bot+bpf-ci@example.com",
            smtp_to=["email1-to@example.com", "email2-to@example.com"],
            smtp_cc=["email1-cc@example.com", "email2-cc@example.com"],
            smtp_pass="super-secret-is-king",
            smtp_http_proxy="http://example.com:8080",
            submitter_allowlist=[
                re.compile("email1-allow@example.com"),
                re.compile("email2-allow@example.com"),
            ],
            ignore_allowlist=True,
            pr_comments_forwarding=None,
            email_ignore_workflows=[],
        )
        expected_cmd = [
            "curl",
            "--max-time",
            "60",
            "--silent",
            "--show-error",
            "--ssl-reqd",
            "smtps://mail.example.com",
            "--mail-from",
            "bot+bpf-ci@example.com",
            "--user",
            f"bot-bpf-ci:super-secret-is-king",
            "--crlf",
            "--upload-file",
            "-",
            "--mail-rcpt",
            "email1-to@example.com",
            "--mail-rcpt",
            "email2-to@example.com",
            "--mail-rcpt",
            "a-user@example.com",
            "--mail-rcpt",
            "email1-cc@example.com",
            "--mail-rcpt",
            "email2-cc@example.com",
            "--proxy",
            "http://example.com:8080",
        ]
        expected_email = read_fixture(
            "test_email_submitter_not_in_allowlist_and_allowlist_disabled.golden"
        )

        to_list, cc_list = ci_results_email_recipients(config, series)
        in_reply_to = get_ci_base(series)["msgid"]
        cmd, email = build_email(
            config,
            to_list,
            cc_list,
            "[PATCH bpf-next] some-subject",
            "my-id",
            "zzzzz\nzz",
            boundary=self.BOUNDARY,
            in_reply_to=in_reply_to,
        )
        self.assertEqual(expected_cmd, cmd)
        self.assertEqual(expected_email, email)

    def test_reply_email_recipients(self):
        mbox = read_test_data_file(
            "test_sync_patches_pr_summary_success/series-970926.mbox"
        )
        parser = email.parser.BytesParser(policy=email.policy.default)
        msg = parser.parsebytes(mbox.encode("utf-8"), headersonly=True)
        self.assertIsNotNone(mbox)
        denylist = [re.compile(".*@vger.kernel.org")]
        to_list, cc_list = reply_email_recipients(msg, denylist=denylist)

        self.assertIn("chen.dylane@linux.dev", to_list)
        self.assertEqual(len(to_list), 17)
        self.assertEqual(len(cc_list), 1)

        allowlist = [re.compile(".*@vger.kernel.org")]
        to_list, cc_list = reply_email_recipients(msg, allowlist=allowlist)
        self.assertEqual(to_list, [])
        self.assertEqual(len(cc_list), 3)

        # test both
        allowlist = [re.compile(".*@linux.dev")]
        denylist = [re.compile(".*@gmail.com")]
        to_list, cc_list = reply_email_recipients(
            msg, allowlist=allowlist, denylist=denylist
        )
        self.assertIn("chen.dylane@linux.dev", to_list)
        self.assertEqual(len(to_list), 3)
        self.assertEqual(len(cc_list), 1)

        # test denylist all
        denylist = [re.compile(".*")]
        to_list, cc_list = reply_email_recipients(msg, denylist=denylist)
        self.assertEqual(to_list, [])
        self.assertEqual(cc_list, [])

        # test denylist all, but the sender
        denylist = [re.compile(".*")]
        to_list, cc_list = reply_email_recipients(
            msg, denylist=denylist, always_reply_to_author=True
        )
        self.assertEqual(to_list, ["chen.dylane@linux.dev"])
        self.assertEqual(cc_list, [])


class TestParsePrRef(unittest.TestCase):
    def test_parse_pr_ref_comprehensive(self):
        test_cases = [
            (
                "series/123456=>main",
                {"series": "series/123456", "series_id": 123456, "target": "main"},
            ),
            (
                "patch/789=>bpf-next",
                {"series": "patch/789", "series_id": 789, "target": "bpf-next"},
            ),
            ("series/42", {"series": "series/42", "series_id": 42}),
            ("series/abc=>target", {"series": "series/abc", "target": "target"}),
            (
                "series/999=>feature/branch-name",
                {
                    "series": "series/999",
                    "series_id": 999,
                    "target": "feature/branch-name",
                },
            ),
            ("", {"series": ""}),
            ("=>", {"series": "", "target": ""}),
            ("series", {"series": "series"}),
            ("=>target", {"series": "", "target": "target"}),
            (
                "series/123=>target=>extra",
                {"series": "series/123", "series_id": 123, "target": "target=>extra"},
            ),
            (
                "path/to/series/456=>target",
                {"series": "path/to/series/456", "target": "target"},
            ),
            ("series/abc123=>target", {"series": "series/abc123", "target": "target"}),
            ("series/123abc=>target", {"series": "series/123abc", "target": "target"}),
            (
                " series/123=>target ",
                {"series": " series/123", "series_id": 123, "target": "target "},
            ),
            (
                "series/1=>target",
                {"series": "series/1", "series_id": 1, "target": "target"},
            ),
            (
                "series/007=>target",
                {"series": "series/007", "series_id": 7, "target": "target"},
            ),
            (
                "series/000=>target",
                {"series": "series/000", "series_id": 0, "target": "target"},
            ),
            ("series/12a34=>target", {"series": "series/12a34", "target": "target"}),
            ("series/a1234=>target", {"series": "series/a1234", "target": "target"}),
            ("series/abc=>target", {"series": "series/abc", "target": "target"}),
            ("series/=>target", {"series": "series/", "target": "target"}),
            (
                "path/123/series/456=>target",
                {"series": "path/123/series/456", "target": "target"},
            ),
            ("series/123!@#=>target", {"series": "series/123!@#", "target": "target"}),
            (
                "série/123=>tärget",
                {"series": "série/123", "series_id": 123, "target": "tärget"},
            ),
            (
                "series/999999999999999999999=>target",
                {
                    "series": "series/999999999999999999999",
                    "series_id": 999999999999999999999,
                    "target": "target",
                },
            ),
            ("series/-123=>target", {"series": "series/-123", "target": "target"}),
            (
                "series/0=>target",
                {"series": "series/0", "series_id": 0, "target": "target"},
            ),
            ("series/123.45=>target", {"series": "series/123.45", "target": "target"}),
            ("series/1e5=>target", {"series": "series/1e5", "target": "target"}),
            ("\n\r\t", {"series": "\n\r\t"}),
            ("/" * 100, {"series": "/" * 100}),
        ]

        def validate_parsed_pr_ref(ref):
            self.assertIsInstance(ref, dict)
            self.assertIn("series", ref)
            self.assertIsInstance(ref["series"], str)
            if "target" in ref:
                self.assertIsInstance(ref["target"], str)
            if "series_id" in ref:
                self.assertIsInstance(ref["series_id"], int)
            valid_keys = {"series", "target", "series_id"}
            self.assertTrue(set(result.keys()).issubset(valid_keys))

        for test_input, expected in test_cases:
            with self.subTest(input=test_input):
                try:
                    result = parse_pr_ref(test_input)
                    validate_parsed_pr_ref(result)
                    self.assertEqual(result, expected)
                except Exception as e:
                    self.fail(
                        f"parse_pr_ref raised {type(e).__name__} for input '{test_input}': {e}"
                    )


class TestForwardPrComments(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = patch("kernel_patches_daemon.github_connector.Github")
        self._gh_mock = patcher.start()
        self.addCleanup(patcher.stop)

        self._bw = BranchWorkerMock()

    async def asyncSetUp(self) -> None:
        patchwork = PatchworkMock(
            server="patchwork.test",
            api_version="1.1",
            search_patterns=[{"archived": False, "project": 399, "delegate": 121173}],
            auth_token="mocktoken",
        )
        self._pw = patchwork
        self.addAsyncCleanup(patchwork.close)

    @aioresponses()
    async def test_forward_pr_comments(self, m: aioresponses) -> None:
        data_path = os.path.join(
            os.path.dirname(__file__),
            "data/test_sync_patches_pr_summary_success",
        )
        test_data = load_test_data(data_path)
        init_pw_responses(m, test_data)

        self._pw.get_blob = AsyncMock()
        mbox = read_test_data_file(
            "test_sync_patches_pr_summary_success/series-970926.mbox"
        )
        self._pw.get_blob.return_value = mbox.encode("utf-8")
        mbox_msgid = "20250611154859.259682-1-chen.dylane@linux.dev"

        self._bw.email_config = MagicMock(
            pr_comments_forwarding=PRCommentsForwardingConfig(
                enabled=True,
                always_reply_to_author=False,
                always_cc=["bpf-ci-test@example.com"],
                commenter_allowlist=["test_user"],
                recipient_denylist=[re.compile(".*@vger.kernel.org")],
                recipient_allowlist=[],
                body_preprocessor_func=None,
            )
        )

        self._bw.patchwork = self._pw
        series = await self._pw.get_series_by_id(970926)

        mock_comment = MagicMock()
        mock_comment.id = 987654
        mock_comment.user.login = "test_user"
        mock_comment.body = "Great work on this fix!\nIn-Reply-To-Subject: `bpf: clear user buf when bpf_d_path failed`"
        mock_comment.html_url = (
            "https://github.com/example/repo/pull/42#issuecomment-987654"
        )

        mock_pr = MagicMock()
        mock_pr.get_issue_comments.return_value = [mock_comment]

        with (
            patch.object(mock_pr, "create_issue_comment") as mock_create_comment,
            patch("kernel_patches_daemon.branch_worker.send_email") as mock_send_email,
        ):
            mock_sent_msg = {"msgid": "forwarded-msg-id@example.com"}
            mock_send_email.return_value = mock_sent_msg

            await self._bw.forward_pr_comments(mock_pr, series)

            mock_create_comment.assert_called_once()
            posted_comment = mock_create_comment.call_args[0][0]
            self.assertIn(
                f"Forwarding comment [{mock_comment.id}]({mock_comment.html_url}) via email",
                posted_comment,
            )
            self.assertIn(f"In-Reply-To: <{mbox_msgid}>", posted_comment)
            self.assertIn(
                f"Patch: https://patchwork.test/project/netdevbpf/patch/{mbox_msgid}/",
                posted_comment,
            )

            mock_send_email.assert_called_once()
            _, to_list, cc_list, subject, body, in_reply_to = mock_send_email.call_args[
                0
            ]

            self.assertIn("chen.dylane@linux.dev", to_list)
            self.assertEqual(len(to_list), 17)
            self.assertIn("bpf-ci-test@example.com", cc_list)
            self.assertEqual(len(cc_list), 2)
            self.assertEqual(
                "Re: [PATCH bpf-next] bpf: clear user buf when bpf_d_path failed",
                subject,
            )
            self.assertEqual(mock_comment.body, body)
            self.assertEqual(f"<{mbox_msgid}>", in_reply_to)

        # The comment marks the forward as done, so a failed fetch posts none.
        self._pw.get_blob.side_effect = RuntimeError("Patchwork is down")
        mock_pr.reset_mock()
        with self.assertRaises(RuntimeError):
            await self._bw.forward_pr_comments(mock_pr, series)
        mock_pr.create_issue_comment.assert_not_called()

    async def test_pr_comment_email_sender(self) -> None:
        forwarding = {"enabled": True, "from": "review@example.com"}
        config = EmailConfig.from_json(
            {"host": "h", "user": "u", "from": "ci@example.com", "pass": "p"}
            | {"pr_comments_forwarding": forwarding}
        )
        msg = EmailMessage()
        msg["From"], msg["Subject"] = "a@example.com", "s"
        with patch("kernel_patches_daemon.branch_worker.send_email") as send_mock:
            await send_pr_comment_email(config, msg, "body")
        self.assertEqual("review@example.com", send_mock.call_args.args[0].smtp_from)


class TestPRCommentBodyPreprocessor(unittest.TestCase):
    def setUp(self) -> None:
        patcher = patch("kernel_patches_daemon.github_connector.Github")
        self._gh_mock = patcher.start()
        self.addCleanup(patcher.stop)
        self._bw = BranchWorkerMock()

    def test_ai_review_comment_preprocessor(self):
        comment_body = read_test_data_file(
            "test_ai_review_comment_preprocessor/comment-body.md"
        )
        expected_email_body = read_test_data_file(
            "test_ai_review_comment_preprocessor/expected-email-body.txt"
        )
        email_body = self._bw.ai_review_comment_preprocessor(comment_body)
        self.assertEqual(email_body, expected_email_body)

    def test_ai_review_comment_preprocessor2(self):
        comment_body = read_test_data_file(
            "test_ai_review_comment_preprocessor/comment-body2.md"
        )
        expected_email_body = read_test_data_file(
            "test_ai_review_comment_preprocessor/expected-email-body2.txt"
        )
        email_body = self._bw.ai_review_comment_preprocessor(comment_body)
        self.assertEqual(email_body, expected_email_body)

    def test_pr_comment_body_to_email_body_with_no_preprocessor(self):
        cfg = PRCommentsForwardingConfig(
            enabled=True,
            always_reply_to_author=False,
            always_cc=[],
            commenter_allowlist=[],
            recipient_allowlist=[],
            recipient_denylist=[],
            body_preprocessor_func=None,
        )
        comment_body = read_test_data_file(
            "test_ai_review_comment_preprocessor/comment-body.md"
        )
        email_body = self._bw.pr_comment_body_to_email_body(cfg, comment_body)
        # Expect no change
        self.assertEqual(email_body, comment_body)

    def test_pr_comment_body_to_email_body_with_valid_preprocessor(self):
        cfg = PRCommentsForwardingConfig(
            enabled=True,
            always_reply_to_author=False,
            always_cc=[],
            commenter_allowlist=[],
            recipient_allowlist=[],
            recipient_denylist=[],
            body_preprocessor_func="ai_review_comment_preprocessor",
        )
        comment_body = read_test_data_file(
            "test_ai_review_comment_preprocessor/comment-body.md"
        )
        expected_email_body = read_test_data_file(
            "test_ai_review_comment_preprocessor/expected-email-body.txt"
        )
        email_body = self._bw.pr_comment_body_to_email_body(cfg, comment_body)
        self.assertEqual(email_body, expected_email_body)

    def test_pr_comment_body_to_email_body_with_invalid_preprocessor(self):
        # Setup: create config with non-existent preprocessor function
        cfg = PRCommentsForwardingConfig(
            enabled=True,
            always_reply_to_author=False,
            always_cc=[],
            commenter_allowlist=[],
            recipient_allowlist=[],
            recipient_denylist=[],
            body_preprocessor_func="nonexistent_function",
        )
        comment_body = read_test_data_file(
            "test_ai_review_comment_preprocessor/comment-body.md"
        )
        email_body = self._bw.pr_comment_body_to_email_body(cfg, comment_body)
        # Expect no change
        self.assertEqual(email_body, comment_body)


class TestFindAiReviewCommentUrl(unittest.TestCase):
    """Tests for BranchWorker._find_ai_review_comment_url"""

    def setUp(self) -> None:
        patcher = patch("kernel_patches_daemon.github_connector.Github")
        self._gh_mock = patcher.start()
        self.addCleanup(patcher.stop)
        self._bw = BranchWorkerMock()

    def _make_comment(self, body: str, html_url: str) -> MagicMock:
        comment = MagicMock()
        comment.body = body
        comment.html_url = html_url
        return comment

    def test_matching_comment_returns_url(self):
        run_id = 12345
        comment = self._make_comment(
            body=f"Review feedback\nCI run summary: https://github.com/org/repo/actions/runs/{run_id}\nMore text",
            html_url="https://github.com/org/repo/pull/1#issuecomment-100",
        )
        result = self._bw._find_ai_review_comment_url(run_id, [comment])
        self.assertEqual(result, "https://github.com/org/repo/pull/1#issuecomment-100")

    def test_no_matching_comment_returns_none(self):
        comment = self._make_comment(
            body="Some unrelated comment without run URL",
            html_url="https://github.com/org/repo/pull/1#issuecomment-200",
        )
        result = self._bw._find_ai_review_comment_url(99999, [comment])
        self.assertIsNone(result)

    def test_empty_comments_returns_none(self):
        result = self._bw._find_ai_review_comment_url(12345, [])
        self.assertIsNone(result)

    def test_multiple_matching_comments_returns_last(self):
        run_id = 12345
        first = self._make_comment(
            body=f"First review\nCI run summary: https://github.com/org/repo/actions/runs/{run_id}",
            html_url="https://github.com/org/repo/pull/1#issuecomment-100",
        )
        second = self._make_comment(
            body=f"Second review\nCI run summary: https://github.com/org/repo/actions/runs/{run_id}",
            html_url="https://github.com/org/repo/pull/1#issuecomment-200",
        )
        result = self._bw._find_ai_review_comment_url(run_id, [first, second])
        self.assertEqual(result, "https://github.com/org/repo/pull/1#issuecomment-200")

    def test_only_exact_run_id_matches(self):
        comment = self._make_comment(
            body="CI run summary: https://github.com/org/repo/actions/runs/1234",
            html_url="https://github.com/org/repo/pull/1#issuecomment-300",
        )
        result = self._bw._find_ai_review_comment_url(12345, [comment])
        self.assertIsNone(result)

    def test_shorter_run_id_does_not_match_longer(self):
        comment = self._make_comment(
            body="CI run summary: https://github.com/org/repo/actions/runs/12345",
            html_url="https://github.com/org/repo/pull/1#issuecomment-300",
        )
        result = self._bw._find_ai_review_comment_url(1234, [comment])
        self.assertIsNone(result)


class TestResolveCheckTargetUrl(unittest.TestCase):
    """Tests for BranchWorker._resolve_check_target_url"""

    def setUp(self) -> None:
        patcher = patch("kernel_patches_daemon.github_connector.Github")
        self._gh_mock = patcher.start()
        self.addCleanup(patcher.stop)
        self._bw = BranchWorkerMock()

    def _make_job(
        self, run_id: int, conclusion: Optional[str], html_url: str
    ) -> MagicMock:
        job = MagicMock()
        job.run_id = run_id
        job.conclusion = conclusion
        job.html_url = html_url
        return job

    def _make_comment(self, body: str, html_url: str) -> MagicMock:
        comment = MagicMock()
        comment.body = body
        comment.html_url = html_url
        return comment

    def test_failed_ai_review_with_comment(self):
        run_id = 55555
        job = self._make_job(
            run_id, "failure", "https://github.com/org/repo/actions/runs/55555/job/1"
        )
        run_metadata = {run_id: "AI Code Review"}
        comment = self._make_comment(
            body=f"Review\nCI run summary: https://github.com/org/repo/actions/runs/{run_id}",
            html_url="https://github.com/org/repo/pull/1#issuecomment-777",
        )
        result = self._bw._resolve_check_target_url(job, run_metadata, [comment])
        self.assertEqual(result, "https://github.com/org/repo/pull/1#issuecomment-777")

    def test_failed_ai_review_no_comment(self):
        run_id = 55555
        job = self._make_job(
            run_id, "failure", "https://github.com/org/repo/actions/runs/55555/job/1"
        )
        run_metadata = {run_id: "AI Code Review"}
        result = self._bw._resolve_check_target_url(job, run_metadata, [])
        self.assertEqual(result, "https://github.com/org/repo/actions/runs/55555/job/1")

    def test_successful_ai_review(self):
        run_id = 55555
        job = self._make_job(
            run_id, "success", "https://github.com/org/repo/actions/runs/55555/job/1"
        )
        run_metadata = {run_id: "AI Code Review"}
        comment = self._make_comment(
            body=f"CI run summary: https://github.com/org/repo/actions/runs/{run_id}",
            html_url="https://github.com/org/repo/pull/1#issuecomment-777",
        )
        result = self._bw._resolve_check_target_url(job, run_metadata, [comment])
        self.assertEqual(result, "https://github.com/org/repo/actions/runs/55555/job/1")

    def test_failed_non_ai_workflow(self):
        run_id = 55555
        job = self._make_job(
            run_id, "failure", "https://github.com/org/repo/actions/runs/55555/job/1"
        )
        run_metadata = {run_id: "Build and Test"}
        result = self._bw._resolve_check_target_url(job, run_metadata, [])
        self.assertEqual(result, "https://github.com/org/repo/actions/runs/55555/job/1")

    def test_pending_ai_review(self):
        run_id = 55555
        job = self._make_job(
            run_id, None, "https://github.com/org/repo/actions/runs/55555/job/1"
        )
        run_metadata = {run_id: "AI Code Review"}
        result = self._bw._resolve_check_target_url(job, run_metadata, [])
        self.assertEqual(result, "https://github.com/org/repo/actions/runs/55555/job/1")


class TestEmailWorkflowFiltering(unittest.IsolatedAsyncioTestCase):
    """Tests for email_ignore_workflows filtering in sync_checks()."""

    def setUp(self) -> None:
        patcher = patch("kernel_patches_daemon.github_connector.Github")
        self._gh_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def _make_email_config(self, ignore_workflows=None):
        return EmailConfig(
            smtp_host="smtp.example.com",
            smtp_port=465,
            smtp_user="user",
            smtp_from="from@example.com",
            smtp_pass="pass",
            smtp_to=[],
            smtp_cc=[],
            smtp_http_proxy=None,
            submitter_allowlist=[],
            ignore_allowlist=False,
            pr_comments_forwarding=None,
            email_ignore_workflows=[re.compile(p) for p in (ignore_workflows or [])],
        )

    def _make_run(self, run_id, name, conclusion):
        run = MagicMock()
        run.id = run_id
        run.name = name
        run.conclusion = conclusion
        run.jobs.return_value = []
        return run

    def _make_pr(self):
        pr = MagicMock()
        pr.html_url = "https://github.com/org/repo/pull/1"
        pr.head.sha = "abc123"
        pr.head.ref = "series/123=>branch"
        pr.labels = []
        pr.get_labels.return_value = []
        pr.get_issue_comments.return_value = []
        return pr

    def _make_series(self):
        pw = get_default_pw_client()
        return Series(pw, SERIES_DATA)

    async def test_pr_summary_check(self):
        """sync_checks() reports the overall CI status as the PR summary check."""
        bw = BranchWorkerMock()
        pr = self._make_pr()
        series = self._make_series()
        runs = [self._make_run(1, "Build and Test", "success")]
        with (
            patch.object(bw.repo, "get_workflow_runs", return_value=runs),
            patch.object(bw, "evaluate_ci_result", new_callable=AsyncMock),
            patch.object(series, "set_check", new_callable=AsyncMock) as set_check,
        ):
            await bw.sync_checks(pr, series)
        set_check.assert_awaited_once_with(
            status=Status.SUCCESS,
            target_url=pr.html_url,
            context=f"{TEST_REPO_BRANCH}-PR",
            description="PR summary",
        )

    async def test_ignored_workflow_excluded_from_email_status(self):
        """A failing ignored workflow should not affect the email status."""
        bw = BranchWorkerMock(
            email=self._make_email_config(ignore_workflows=["AI Code Review"]),
        )

        runs = [
            self._make_run(1, "Build and Test", "success"),
            self._make_run(2, "AI Code Review", "failure"),
        ]

        pr = self._make_pr()
        series = self._make_series()

        with (
            patch.object(bw.repo, "get_workflow_runs", return_value=runs),
            patch.object(bw, "evaluate_ci_result", new_callable=AsyncMock) as mock_eval,
            patch.object(
                bw, "submit_pr_summary", new_callable=AsyncMock
            ) as mock_summary,
        ):
            await bw.sync_checks(pr, series)

            mock_summary.assert_called_once()
            summary_status = mock_summary.call_args.kwargs.get(
                "status", mock_summary.call_args[1].get("status")
            )
            self.assertEqual(summary_status, Status.FAILURE)

            mock_eval.assert_called_once()
            eval_status = mock_eval.call_args[0][0]
            self.assertEqual(eval_status, Status.SUCCESS)

    async def test_no_ignored_workflows_all_count(self):
        """With no ignored workflows, all statuses affect email status."""
        bw = BranchWorkerMock(
            email=self._make_email_config(ignore_workflows=[]),
        )

        runs = [
            self._make_run(1, "Build and Test", "success"),
            self._make_run(2, "AI Code Review", "failure"),
        ]

        pr = self._make_pr()
        series = self._make_series()

        with (
            patch.object(bw.repo, "get_workflow_runs", return_value=runs),
            patch.object(bw, "evaluate_ci_result", new_callable=AsyncMock) as mock_eval,
            patch.object(bw, "submit_pr_summary", new_callable=AsyncMock),
        ):
            await bw.sync_checks(pr, series)

            eval_status = mock_eval.call_args[0][0]
            self.assertEqual(eval_status, Status.FAILURE)

    async def test_all_runs_ignored_email_status_is_skipped(self):
        """When all runs are ignored, email status should be SKIPPED."""
        bw = BranchWorkerMock(
            email=self._make_email_config(ignore_workflows=["AI Code Review"]),
        )

        runs = [
            self._make_run(1, "AI Code Review", "failure"),
        ]

        pr = self._make_pr()
        series = self._make_series()

        with (
            patch.object(bw.repo, "get_workflow_runs", return_value=runs),
            patch.object(bw, "evaluate_ci_result", new_callable=AsyncMock) as mock_eval,
            patch.object(bw, "submit_pr_summary", new_callable=AsyncMock),
        ):
            await bw.sync_checks(pr, series)

            eval_status = mock_eval.call_args[0][0]
            self.assertEqual(eval_status, Status.SKIPPED)

    async def test_no_email_config_no_filtering(self):
        """With no email config, ignored_email_workflows should be empty."""
        bw = BranchWorkerMock(email=None)

        runs = [
            self._make_run(1, "Build and Test", "success"),
            self._make_run(2, "AI Code Review", "failure"),
        ]

        pr = self._make_pr()
        series = self._make_series()

        with (
            patch.object(bw.repo, "get_workflow_runs", return_value=runs),
            patch.object(bw, "evaluate_ci_result", new_callable=AsyncMock) as mock_eval,
            patch.object(bw, "submit_pr_summary", new_callable=AsyncMock),
        ):
            await bw.sync_checks(pr, series)

            eval_status = mock_eval.call_args[0][0]
            self.assertEqual(eval_status, Status.FAILURE)

    async def test_ignored_success_also_excluded(self):
        """Even successful ignored workflows should be excluded from email status."""
        bw = BranchWorkerMock(
            email=self._make_email_config(ignore_workflows=["Lint"]),
        )

        runs = [
            self._make_run(1, "Lint", "success"),
        ]

        pr = self._make_pr()
        series = self._make_series()

        with (
            patch.object(bw.repo, "get_workflow_runs", return_value=runs),
            patch.object(bw, "evaluate_ci_result", new_callable=AsyncMock) as mock_eval,
            patch.object(
                bw, "submit_pr_summary", new_callable=AsyncMock
            ) as mock_summary,
        ):
            await bw.sync_checks(pr, series)

            summary_status = mock_summary.call_args.kwargs.get(
                "status", mock_summary.call_args[1].get("status")
            )
            self.assertEqual(summary_status, Status.SUCCESS)

            eval_status = mock_eval.call_args[0][0]
            self.assertEqual(eval_status, Status.SKIPPED)

    async def test_regex_pattern_matches_workflow(self):
        """A regex pattern should match workflow names via search()."""
        bw = BranchWorkerMock(
            email=self._make_email_config(ignore_workflows=["AI.*"]),
        )

        runs = [
            self._make_run(1, "Build and Test", "success"),
            self._make_run(2, "AI Code Review", "failure"),
        ]

        pr = self._make_pr()
        series = self._make_series()

        with (
            patch.object(bw.repo, "get_workflow_runs", return_value=runs),
            patch.object(bw, "evaluate_ci_result", new_callable=AsyncMock) as mock_eval,
            patch.object(bw, "submit_pr_summary", new_callable=AsyncMock),
        ):
            await bw.sync_checks(pr, series)

            eval_status = mock_eval.call_args[0][0]
            self.assertEqual(eval_status, Status.SUCCESS)

    async def test_ignored_workflow_jobs_excluded_from_email(self):
        """Jobs of an ignored workflow must not end up in the email either."""
        bw = BranchWorkerMock(
            email=self._make_email_config(ignore_workflows=["AI Code Review"]),
        )

        def job(name):
            # NB: `name` is a MagicMock constructor argument, so it has to be
            # assigned separately to become an attribute.
            job = MagicMock(conclusion="failure")
            job.name = name
            return job

        runs = [
            self._make_run(1, "Build and Test", "failure"),
            self._make_run(2, "AI Code Review", "failure"),
        ]
        runs[0].jobs.return_value = [job("build")]
        runs[1].jobs.return_value = [job("review")]

        pr = self._make_pr()
        series = self._make_series()

        with (
            patch.object(bw.repo, "get_workflow_runs", return_value=runs),
            patch.object(series, "set_check", new_callable=AsyncMock),
            patch.object(bw, "evaluate_ci_result", new_callable=AsyncMock) as mock_eval,
            patch.object(bw, "submit_pr_summary", new_callable=AsyncMock),
        ):
            await bw.sync_checks(pr, series)

            email_jobs = mock_eval.call_args[0][3]
            self.assertEqual([j.name for j in email_jobs], ["build"])


class TestBaseBrokenCIStatus(unittest.IsolatedAsyncioTestCase):
    """Tests for base-branch-failure detection to avoid spamming series PRs."""

    def setUp(self) -> None:
        patcher = patch("kernel_patches_daemon.github_connector.Github")
        self._gh_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def _make_run(self, run_id, name, conclusion, jobs=None):
        run = MagicMock()
        run.id = run_id
        run.name = name
        run.conclusion = conclusion
        run.jobs.return_value = jobs or []
        return run

    def _make_job(self, name, conclusion, run_id=1):
        job = MagicMock(conclusion=conclusion, run_id=run_id, steps=[])
        job.name = name
        job.html_url = f"https://github.com/org/repo/actions/runs/{run_id}/job/1"
        return job

    def _make_pr(self):
        pr = MagicMock()
        pr.html_url = "https://github.com/org/repo/pull/1"
        pr.head.sha = "abc123"
        pr.head.ref = "series/123=>branch"
        pr.labels = []
        pr.get_labels.return_value = []
        pr.get_issue_comments.return_value = []
        return pr

    def _make_series(self):
        pw = get_default_pw_client()
        return Series(pw, SERIES_DATA)

    def test_refresh_base_ci_status_maps_job_conclusions(self):
        bw = BranchWorkerMock()

        run = self._make_run(
            1,
            "Build and Test",
            "failure",
            jobs=[
                self._make_job("build", "failure"),
                self._make_job("test", "success"),
            ],
        )
        cancelled_run = self._make_run(
            2,
            "Build and Test",
            "cancelled",
            jobs=[
                self._make_job("build", "cancelled"),
                self._make_job("test", "cancelled"),
            ],
        )
        branch_mock = MagicMock()
        branch_mock.commit.sha = "deadbeef"

        with (
            patch.object(bw.repo, "get_branch", return_value=branch_mock) as get_branch,
            patch.object(
                bw.repo, "get_workflow_runs", return_value=[run, cancelled_run]
            ),
        ):
            bw.refresh_base_ci_status()

            get_branch.assert_called_once_with(f"{TEST_REPO_BRANCH}_test")
            self.assertEqual(
                bw.base_ci_status,
                {"build": Status.FAILURE, "test": Status.SUCCESS},
            )

    def test_refresh_base_ci_status_missing_branch(self):
        bw = BranchWorkerMock()
        bw.base_ci_status = {"stale": Status.FAILURE}

        with patch.object(
            bw.repo, "get_branch", side_effect=GithubException(404, "Not found", None)
        ):
            bw.refresh_base_ci_status()

            self.assertEqual(bw.base_ci_status, {})

    async def test_series_failure_matching_broken_base_is_suppressed(self):
        """A series PR failure that matches a known base-branch failure
        should not flip the overall/email status to FAILURE."""
        bw = BranchWorkerMock()
        bw.base_ci_status = {"build": Status.FAILURE}

        run = self._make_run(
            1, "Build and Test", "failure", jobs=[self._make_job("build", "failure")]
        )

        pr = self._make_pr()
        series = self._make_series()

        with (
            patch.object(bw.repo, "get_workflow_runs", return_value=[run]),
            patch.object(series, "set_check", new_callable=AsyncMock),
            patch.object(bw, "evaluate_ci_result", new_callable=AsyncMock) as mock_eval,
            patch.object(
                bw, "submit_pr_summary", new_callable=AsyncMock
            ) as mock_summary,
        ):
            await bw.sync_checks(pr, series)

            summary_status = mock_summary.call_args.kwargs.get(
                "status", mock_summary.call_args[1].get("status")
            )
            self.assertEqual(summary_status, Status.PENDING)

            eval_status = mock_eval.call_args[0][0]
            self.assertEqual(eval_status, Status.PENDING)

    async def test_series_failure_not_matching_base_is_reported(self):
        """A failure that does not match a known base-branch failure should
        still be reported as a real failure."""
        bw = BranchWorkerMock()
        bw.base_ci_status = {"unrelated_job": Status.FAILURE}

        run = self._make_run(
            1, "Build and Test", "failure", jobs=[self._make_job("build", "failure")]
        )

        pr = self._make_pr()
        series = self._make_series()

        with (
            patch.object(bw.repo, "get_workflow_runs", return_value=[run]),
            patch.object(series, "set_check", new_callable=AsyncMock),
            patch.object(bw, "evaluate_ci_result", new_callable=AsyncMock) as mock_eval,
            patch.object(bw, "submit_pr_summary", new_callable=AsyncMock),
        ):
            await bw.sync_checks(pr, series)

            eval_status = mock_eval.call_args[0][0]
            self.assertEqual(eval_status, Status.FAILURE)

    async def test_partial_failure_beyond_base_is_reported(self):
        """If a run has additional failing jobs beyond those known to fail on
        the base, the failure must still be surfaced."""
        bw = BranchWorkerMock()
        bw.base_ci_status = {"build": Status.FAILURE}

        run = self._make_run(
            1,
            "Build and Test",
            "failure",
            jobs=[
                self._make_job("build", "failure"),
                self._make_job("new_test", "failure"),
            ],
        )

        pr = self._make_pr()
        series = self._make_series()

        with (
            patch.object(bw.repo, "get_workflow_runs", return_value=[run]),
            patch.object(series, "set_check", new_callable=AsyncMock),
            patch.object(bw, "evaluate_ci_result", new_callable=AsyncMock) as mock_eval,
            patch.object(bw, "submit_pr_summary", new_callable=AsyncMock),
        ):
            await bw.sync_checks(pr, series)

            eval_status = mock_eval.call_args[0][0]
            self.assertEqual(eval_status, Status.FAILURE)
