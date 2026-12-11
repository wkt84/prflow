"""prflow のテスト（標準ライブラリの unittest のみ）。

実行: python -m unittest -v
"""

from __future__ import annotations

import copy
import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stderr
from typing import Any
from unittest import mock

import prflow

OWNER, REPO, NUM = "owner", "repo", 123
TARGET = prflow.Target(OWNER, REPO, NUM)
ACTOR = "maintainer"
SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "0123456789abcdef0123456789abcdef01234567"


# ---------------------------------------------------------------------------
# テスト用データ


def make_pr(sha: str = SHA_A, state: str = "open", draft: bool = False, merged: bool = False,
            author: str | None = ACTOR, head_repo: str | None = "owner/repo") -> dict[str, Any]:
    return {
        "number": NUM,
        "state": state,
        "draft": draft,
        "merged": merged,
        "mergeable": None,
        "user": {"login": author} if author else None,
        "head": {"sha": sha, "repo": {"full_name": head_repo} if head_repo else None},
        "base": {"sha": "f" * 40, "repo": {"full_name": "owner/repo"}},
    }


def review_body(header: str = "Codex review", sha: str = SHA_A, verdict: str = "LGTM",
                middle: str = "指摘なし") -> str:
    return f"{header}\n対象: {sha}\n\n{middle}\n\n判定: {verdict}"


def make_review(rid: int, body: str, *, author: str | None = ACTOR, state: str = "COMMENTED",
                commit_id: str | None = SHA_A,
                submitted_at: str | None = "2026-12-11T10:00:00Z") -> dict[str, Any]:
    r: dict[str, Any] = {
        "id": rid,
        "user": {"login": author} if author else None,
        "body": body,
        "state": state,
        "commit_id": commit_id,
        "html_url": f"https://github.com/owner/repo/pull/123#pullrequestreview-{rid}",
    }
    if submitted_at is not None:
        r["submitted_at"] = submitted_at
    return r


def make_issue_comment(cid: int, body: str, author: str | None = ACTOR,
                       created: str = "2026-12-11T10:00:00Z",
                       updated: str | None = None) -> dict[str, Any]:
    return {
        "id": cid,
        "user": {"login": author} if author else None,
        "body": body,
        "created_at": created,
        "updated_at": updated or created,
        "html_url": "https://example.invalid/",
    }


def make_review_comment(cid: int, body: str, *, review_id: int | None = 1,
                        in_reply_to: int | None = None, line: int | None = 10) -> dict[str, Any]:
    c: dict[str, Any] = {
        "id": cid,
        "user": {"login": ACTOR},
        "body": body,
        "pull_request_review_id": review_id,
        "path": "src/app.py",
        "line": line,
        "original_commit_id": SHA_A,
        "created_at": "2026-12-11T10:00:00Z",
        "updated_at": "2026-12-11T10:00:00Z",
        "diff_hunk": "@@ -1 +1 @@",
    }
    if in_reply_to is not None:
        c["in_reply_to_id"] = in_reply_to
    return c


def evaluate(reviews_raw: list[dict[str, Any]], head: str = SHA_A, actor: str = ACTOR):
    warnings: list[str] = []
    reviews = prflow.project_reviews(reviews_raw, warnings)
    ev = prflow.evaluate_latest_protocol_review(reviews, actor, head, warnings)
    return ev, warnings


class FakeClient:
    """パスごとに応答を返す。応答がリストのリストなら呼び出しごとに順に返す。"""

    def __init__(self, pr: Any, issue_comments=None, reviews=None, review_comments=None):
        self.calls: list[str] = []
        p = f"repos/{OWNER}/{REPO}"
        self.routes = {
            f"{p}/pulls/{NUM}": pr if isinstance(pr, list) else [pr],
            f"{p}/issues/{NUM}/comments": [issue_comments or []],
            f"{p}/pulls/{NUM}/reviews": [reviews or []],
            f"{p}/pulls/{NUM}/comments": [review_comments or []],
        }
        self.counts: dict[str, int] = {}

    def _next(self, path: str):
        self.calls.append(path)
        seq = self.routes[path]
        i = self.counts.get(path, 0)
        self.counts[path] = i + 1
        return copy.deepcopy(seq[min(i, len(seq) - 1)])

    def get_object(self, path):
        return self._next(path)

    def get_list(self, path):
        return self._next(path)


# ---------------------------------------------------------------------------
# 引数


class ArgumentTests(unittest.TestCase):
    def test_valid_urls(self):
        t = prflow.parse_pr_url("https://github.com/Owner-1/my.repo_x/pull/42")
        self.assertEqual((t.owner, t.repo, t.number), ("Owner-1", "my.repo_x", 42))
        self.assertEqual(prflow.parse_pr_url("https://github.com/o/r/pull/7/").number, 7)

    def test_invalid_urls(self):
        for url in [
            "http://github.com/o/r/pull/1",
            "https://gitlab.com/o/r/pull/1",
            "https://github.com/o/r/pulls/1",
            "https://github.com/o/r/pull/0",
            "https://github.com/o/r/pull/01",
            "https://github.com/o/r/pull/-1",
            "https://github.com/o/r/pull/1/files",
            "https://github.com/o/r/pull/1?x=1",
            "https://github.com/o/r/pull/1#discussion",
            "https://github.com/o/../pull/1",
            "https://github.com/o/r/issues/1",
            "o/r#1",
            "123",
        ]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                prflow.parse_pr_url(url)

    def test_actor(self):
        self.assertEqual(prflow.validate_actor("Maintainer-1"), "Maintainer-1")
        for bad in ["", "-x", "a b", "x" * 40, "../x"]:
            with self.subTest(actor=bad), self.assertRaises(ValueError):
                prflow.validate_actor(bad)


# ---------------------------------------------------------------------------
# 判定レビュー


class ProtocolReviewTests(unittest.TestCase):
    def test_no_candidate_is_null(self):
        ev, _ = evaluate([make_review(1, "LGTM!"), make_review(2, "")])
        self.assertIsNone(ev.output)
        self.assertFalse(ev.valid)

    def test_valid_lgtm_on_current_head(self):
        ev, w = evaluate([make_review(10, review_body())])
        self.assertEqual(ev.output, {"id": 10, "commit_id": SHA_A, "verdict": "lgtm", "current_head": True})
        self.assertTrue(ev.valid)
        self.assertEqual(w, [])

    def test_changes_required_on_old_head(self):
        ev, _ = evaluate([make_review(10, review_body("Codex re-review", verdict="要修正"))], head=SHA_B)
        self.assertEqual(ev.output["verdict"], "changes_required")
        self.assertFalse(ev.output["current_head"])

    def test_sha_mismatch_with_commit_id_is_unknown(self):
        ev, w = evaluate([make_review(10, review_body(sha=SHA_B), commit_id=SHA_A)])
        self.assertEqual(ev.output["verdict"], "unknown")
        self.assertFalse(ev.valid)
        self.assertTrue(any("does not match API commit_id" in x for x in w))

    def test_missing_commit_id_is_unknown(self):
        ev, _ = evaluate([make_review(10, review_body(), commit_id=None)])
        self.assertEqual(ev.output["verdict"], "unknown")
        self.assertFalse(ev.output["current_head"])

    def test_invalid_verdict_formats(self):
        for body in [
            review_body(verdict="OK"),
            review_body(verdict="lgtm"),
            "Codex review\n対象: " + SHA_A + "\n判定: LGTM\n追記",
            "Codex review\n対象: " + SHA_A.upper() + "\n判定: LGTM",
            "Codex review\n対象: " + SHA_A[:7] + "\n判定: LGTM",
            "Codex review\n対象：" + SHA_A + "\n判定: LGTM",
            "Codex review\n\n対象: " + SHA_A + "\n判定: LGTM",
            "Codex review\n対象: " + SHA_A,
            "Codex review\n判定: LGTM",
            "Codex review",
        ]:
            with self.subTest(body=body):
                ev, _ = evaluate([make_review(10, body)])
                self.assertEqual(ev.output["verdict"], "unknown")

    def test_header_must_match_exactly(self):
        for header in [" Codex review", "codex review", "Codex Review", "Codex review:", "Codex re-review!"]:
            with self.subTest(header=header):
                ev, _ = evaluate([make_review(10, review_body(header=header))])
                self.assertIsNone(ev.output)

    def test_crlf_and_trailing_whitespace_are_accepted(self):
        body = f"Codex review  \r\n対象: {SHA_A}\t\r\n\r\n本文\r\n判定: 要修正 \r\n\r\n"
        ev, _ = evaluate([make_review(10, body)])
        self.assertEqual(ev.output["verdict"], "changes_required")

    def test_known_footer_is_stripped(self):
        # 実機（PR #1）で Cloud から投稿した本文そのもの。
        footer = "\n\n---\n_Generated by [Claude Code](https://claude.ai/code)_"
        for body in [
            review_body() + footer,
            review_body() + "\n" + footer + "\n",
            (review_body() + footer).replace("\n", "\r\n"),
        ]:
            with self.subTest(body=body):
                ev, w = evaluate([make_review(10, body)])
                self.assertEqual(ev.output["verdict"], "lgtm")
                self.assertEqual(w, [])

    def test_other_footers_are_not_stripped(self):
        for footer in [
            "\n\n---\n_Generated by [Claude Code](https://claude.ai/code)_" * 2,
            "\n---\n_Generated by [Claude Code](https://claude.ai/code)_",
            "\n\n---\n_Generated by [Claude Code](https://example.com/)_",
            "\n\n---\n_Generated by Claude Code_",
            "\n\n---\nsigned by someone",
        ]:
            with self.subTest(footer=footer):
                ev, _ = evaluate([make_review(10, review_body() + footer)])
                self.assertEqual(ev.output["verdict"], "unknown")

    def test_footer_is_kept_in_output_body(self):
        footer = "\n\n---\n_Generated by [Claude Code](https://claude.ai/code)_"
        w: list[str] = []
        out = prflow.project_reviews([make_review(10, review_body() + footer)], w)
        self.assertTrue(out[0]["body"].endswith(footer))

    def test_invalid_latest_does_not_fall_back_to_older_lgtm(self):
        ev, _ = evaluate([
            make_review(10, review_body(), submitted_at="2026-12-11T10:00:00Z"),
            make_review(11, review_body(verdict="たぶんOK"), submitted_at="2026-12-11T11:00:00Z"),
        ])
        self.assertEqual(ev.output["id"], 11)
        self.assertEqual(ev.output["verdict"], "unknown")
        self.assertIsNone(ev.review)

    def test_latest_selected_by_submitted_at_then_id(self):
        # ID が小さくても提出時刻が新しい方が最新。
        ev, _ = evaluate([
            make_review(20, review_body(), submitted_at="2026-12-11T10:00:00Z"),
            make_review(15, review_body(verdict="要修正"), submitted_at="2026-12-11T11:00:00Z"),
        ])
        self.assertEqual((ev.output["id"], ev.output["verdict"]), (15, "changes_required"))
        # 同一秒は ID 順。
        ev, _ = evaluate([
            make_review(21, review_body(verdict="要修正"), submitted_at="2026-12-11T10:00:00Z"),
            make_review(20, review_body(), submitted_at="2026-12-11T10:00:00Z"),
        ])
        self.assertEqual(ev.output["id"], 21)

    def test_third_party_fake_review_is_ignored(self):
        ev, w = evaluate([
            make_review(10, review_body(verdict="要修正")),
            make_review(11, review_body(), author="attacker", submitted_at="2026-12-11T12:00:00Z"),
        ])
        self.assertEqual((ev.output["id"], ev.output["verdict"]), (10, "changes_required"))
        self.assertTrue(any("untrusted author 'attacker'" in x for x in w))

    def test_actor_is_case_insensitive(self):
        ev, _ = evaluate([make_review(10, review_body(), author="MainTainer")])
        self.assertEqual(ev.output["verdict"], "lgtm")

    def test_pending_review_is_excluded(self):
        pending = make_review(11, review_body(verdict="要修正"), state="PENDING", submitted_at=None)
        del pending["commit_id"]
        ev, w = evaluate([make_review(10, review_body()), pending])
        self.assertEqual(ev.output["id"], 10)
        self.assertEqual(w, [])

    def test_non_commented_state_is_ignored(self):
        ev, _ = evaluate([
            make_review(10, review_body(verdict="要修正")),
            make_review(11, review_body(), state="APPROVED", submitted_at="2026-12-11T12:00:00Z"),
        ])
        self.assertEqual(ev.output["id"], 10)

    def test_empty_and_response_reviews_are_not_candidates(self):
        ev, _ = evaluate([
            make_review(10, review_body(verdict="要修正")),
            make_review(11, "", submitted_at="2026-12-11T11:00:00Z"),
            make_review(12, f"Claude response\nprflow:ready review=10 head={SHA_A}",
                        submitted_at="2026-12-11T12:00:00Z"),
            make_review(13, None, submitted_at="2026-12-11T13:00:00Z"),
        ])
        self.assertEqual((ev.output["id"], ev.output["verdict"]), (10, "changes_required"))

    def test_newer_candidate_with_unknown_author_is_unknown(self):
        ev, w = evaluate([
            make_review(10, review_body()),
            make_review(11, review_body(), author=None, submitted_at="2026-12-11T12:00:00Z"),
        ])
        self.assertEqual(ev.output, {"id": None, "commit_id": None, "verdict": "unknown", "current_head": None})
        self.assertTrue(any("cannot determine" in x for x in w))

    def test_candidate_with_unknown_submitted_at_is_unknown(self):
        ev, _ = evaluate([
            make_review(10, review_body()),
            make_review(11, review_body(), submitted_at=None),
        ])
        self.assertEqual(ev.output["verdict"], "unknown")
        ev, _ = evaluate([
            make_review(10, review_body()),
            make_review(11, review_body(), submitted_at="yesterday"),
        ])
        self.assertEqual(ev.output["verdict"], "unknown")

    def test_older_uncertain_candidate_does_not_block(self):
        ev, _ = evaluate([
            make_review(9, review_body(), author=None, submitted_at="2026-12-11T09:00:00Z"),
            make_review(10, review_body(verdict="要修正")),
        ])
        self.assertEqual((ev.output["id"], ev.output["verdict"]), (10, "changes_required"))


# ---------------------------------------------------------------------------
# 回答完了宣言（COMMENT レビュー方式）

FOOTER = "\n\n---\n_Generated by [Claude Code](https://claude.ai/code)_"


def ready_body(review_id: int = 10, head: str = SHA_B) -> str:
    return f"Claude response\nprflow:ready review={review_id} head={head}"


def judgment(rid: int = 10, sha: str = SHA_A, verdict: str = "要修正",
             at: str = "2026-12-11T10:00:00Z") -> dict[str, Any]:
    return make_review(rid, review_body(sha=sha, verdict=verdict), commit_id=sha, submitted_at=at)


def declaration(rid: int = 20, body: str | None = None, *, commit_id: str = SHA_B,
                at: str = "2026-12-11T11:00:00Z", **kw) -> dict[str, Any]:
    return make_review(rid, ready_body() if body is None else body, commit_id=commit_id,
                       submitted_at=at, **kw)


def snapshot(reviews_raw, head: str = SHA_B, issue_comments=None):
    raw = prflow.RawData(make_pr(sha=head), issue_comments or [], reviews_raw, [])
    return prflow.build_snapshot(TARGET, ACTOR, raw)


class DeclarationTests(unittest.TestCase):
    def test_valid_declaration(self):
        snap = snapshot([judgment(), declaration()])
        self.assertEqual(snap["response_complete"],
                         {"source": "review", "id": 20, "review_id": 10, "head_sha": SHA_B})
        self.assertEqual(snap["warnings"], [])
        # 宣言は判定候補に混ざらない。
        self.assertEqual(snap["latest_protocol_review"]["id"], 10)

    def test_valid_with_cloud_footer_and_crlf(self):
        for body in [ready_body() + FOOTER, ready_body() + "\n", (ready_body() + FOOTER).replace("\n", "\r\n")]:
            with self.subTest(body=body):
                self.assertIsNotNone(snapshot([judgment(), declaration(body=body)])["response_complete"])

    def test_same_head_rebuttal_is_valid(self):
        # push せず同一 HEAD で反論する場合。
        snap = snapshot([judgment(sha=SHA_A), declaration(body=ready_body(head=SHA_A), commit_id=SHA_A)],
                        head=SHA_A)
        self.assertEqual(snap["response_complete"]["head_sha"], SHA_A)

    def test_pushed_but_not_declared(self):
        snap = snapshot([judgment()])
        self.assertIsNone(snap["response_complete"])
        self.assertFalse(snap["latest_protocol_review"]["current_head"])

    def test_push_after_declaration_invalidates(self):
        snap = snapshot([judgment(), declaration()], head=SHA_C)
        self.assertIsNone(snap["response_complete"])
        self.assertTrue(any("head= does not match the current HEAD" in w for w in snap["warnings"]))

    def test_old_review_id_is_invalid(self):
        snap = snapshot([
            judgment(5, at="2026-12-11T09:00:00Z"),
            judgment(10),
            declaration(body=ready_body(review_id=5)),
        ])
        self.assertIsNone(snap["response_complete"])
        self.assertTrue(any("is not the latest protocol review 10" in w for w in snap["warnings"]))

    def test_declaration_older_than_judgment_is_ignored_silently(self):
        snap = snapshot([judgment(at="2026-12-11T12:00:00Z"), declaration(at="2026-12-11T11:00:00Z")])
        self.assertIsNone(snap["response_complete"])
        self.assertEqual(snap["warnings"], [])

    def test_new_judgment_supersedes_previous_declaration(self):
        # 宣言の後に新しい判定（要修正）が出たら、古い宣言は無効。
        snap = snapshot([
            judgment(10, at="2026-12-11T10:00:00Z"),
            declaration(20, at="2026-12-11T11:00:00Z"),
            judgment(30, sha=SHA_B, at="2026-12-11T12:00:00Z"),
        ])
        self.assertEqual(snap["latest_protocol_review"]["id"], 30)
        self.assertIsNone(snap["response_complete"])

    def test_same_second_uses_review_id_order(self):
        same = "2026-12-11T10:00:00Z"
        snap = snapshot([judgment(10, at=same), declaration(11, at=same)])
        self.assertEqual(snap["response_complete"]["id"], 11)
        snap = snapshot([judgment(10, at=same), declaration(9, at=same)])
        self.assertIsNone(snap["response_complete"])

    def test_latest_valid_declaration_is_returned(self):
        snap = snapshot([
            judgment(),
            declaration(20, at="2026-12-11T11:00:00Z"),
            declaration(21, at="2026-12-11T11:30:00Z"),
            declaration(22, body=ready_body() + "\n補足", at="2026-12-11T12:00:00Z"),
        ])
        self.assertEqual(snap["response_complete"]["id"], 21)
        self.assertTrue(any("review 22 is not a valid" in w for w in snap["warnings"]))

    def test_invalid_formats(self):
        for body in [
            ready_body() + "\n署名",
            "署名\n" + ready_body(),
            "Claude response \nprflow:ready review=10 head=" + SHA_B,
            "Claude Response\nprflow:ready review=10 head=" + SHA_B,
            "Claude response\nprflow:ready  review=10 head=" + SHA_B,
            "Claude response\nprflow:ready review=10 head=" + SHA_B.upper(),
            "Claude response\nprflow:ready review=10 head=" + SHA_B[:7],
            "Claude response\nprflow:ready review=010 head=" + SHA_B,
            "Claude response\nprflow:ready head=" + SHA_B + " review=10",
            "Claude response\n\nprflow:ready review=10 head=" + SHA_B,
            "Claude response",
            ready_body() + FOOTER + FOOTER,
        ]:
            with self.subTest(body=body):
                self.assertIsNone(snapshot([judgment(), declaration(body=body)])["response_complete"])

    def test_commit_id_must_match_head(self):
        snap = snapshot([judgment(), declaration(commit_id=SHA_A)])
        self.assertIsNone(snap["response_complete"])
        self.assertTrue(any("API commit_id does not match head=" in w for w in snap["warnings"]))

    def test_untrusted_or_unknown_author_and_state(self):
        for kw in [{"author": "attacker"}, {"author": None}, {"state": "APPROVED"}]:
            with self.subTest(kw=kw):
                self.assertIsNone(snapshot([judgment(), declaration(**kw)])["response_complete"])

    def test_unknown_submitted_at_is_invalid(self):
        decl = declaration()
        del decl["submitted_at"]
        snap = snapshot([judgment(), decl])
        self.assertIsNone(snap["response_complete"])
        self.assertTrue(any("submitted_at is unknown" in w for w in snap["warnings"]))

    def test_invalid_latest_judgment_disables_declarations(self):
        snap = snapshot([
            judgment(10),
            make_review(15, review_body(sha=SHA_B, verdict="?"), commit_id=SHA_B,
                        submitted_at="2026-12-11T10:30:00Z"),
            declaration(body=ready_body(review_id=10)),
            declaration(21, body=ready_body(review_id=15), at="2026-12-11T11:30:00Z"),
        ])
        self.assertEqual(snap["latest_protocol_review"]["verdict"], "unknown")
        self.assertIsNone(snap["response_complete"])

    def test_empty_review_and_pr_comment_marker_are_not_declarations(self):
        snap = snapshot(
            [judgment(), make_review(20, "", commit_id=SHA_B, submitted_at="2026-12-11T11:00:00Z")],
            issue_comments=[make_issue_comment(1, f"prflow:ready review=10 head={SHA_B}",
                                               created="2026-12-11T11:00:00Z")],
        )
        self.assertIsNone(snap["response_complete"])

    def test_declaration_on_lgtm_is_still_reported(self):
        # 判定内容による扱い（LGTM 後は再レビューしない）はエージェント側で行う。
        snap = snapshot([judgment(sha=SHA_B, verdict="LGTM"), declaration()])
        self.assertEqual(snap["response_complete"]["id"], 20)

    def test_declaration_changed_during_refetch(self):
        # PR #2 のレビューで指摘された順序: 初回に宣言 11 を検出 → 再取得で通常コメントを取得
        # → 同じ HEAD で追加回答と宣言 12 が投稿される → レビューを取得。
        client = FakeClient(make_pr(SHA_B))
        client.routes["repos/owner/repo/pulls/123/reviews"] = [
            [judgment(), declaration(11)],
            [judgment(), declaration(11), declaration(12, at="2026-12-11T11:05:00Z")],
        ]
        client.routes["repos/owner/repo/issues/123/comments"] = [
            [], [], [make_issue_comment(1, "追加回答")]]
        with redirect_stderr(io.StringIO()):
            snap = prflow.collect_snapshot(client, TARGET, ACTOR)
        self.assertEqual(snap["response_complete"]["id"], 12)
        self.assertEqual([c["body"] for c in snap["pr_comments"]], ["追加回答"])
        self.assertEqual(len(client.calls), 15)

    def test_declaration_keeps_changing_is_error(self):
        client = FakeClient(make_pr(SHA_B))
        client.routes["repos/owner/repo/pulls/123/reviews"] = [
            [judgment()] + [declaration(20 + i, at=f"2026-12-11T11:0{i}:00Z") for i in range(k + 1)]
            for k in range(6)
        ]
        with redirect_stderr(io.StringIO()), self.assertRaisesRegex(prflow.PrflowError, "kept changing"):
            prflow.collect_snapshot(client, TARGET, ACTOR)
        self.assertEqual(len(client.calls), 20)  # 初回 + 再取得 3 回

    def test_declaration_invalidated_during_refetch(self):
        # 再取得中に push されて宣言が無効になった場合は、宣言なしの結果を返す。
        client = FakeClient([make_pr(SHA_B), make_pr(SHA_B), make_pr(SHA_C)],
                            reviews=[judgment(), declaration()])
        with redirect_stderr(io.StringIO()):
            snap = prflow.collect_snapshot(client, TARGET, ACTOR)
        self.assertIsNone(snap["response_complete"])
        self.assertEqual(snap["pr"]["head_sha"], SHA_C)

    def test_detection_triggers_refetch(self):
        client = FakeClient(make_pr(SHA_B), reviews=[judgment(), declaration()])
        with redirect_stderr(io.StringIO()) as err:
            snap = prflow.collect_snapshot(client, TARGET, ACTOR)
        self.assertEqual(len(client.calls), 10)
        self.assertIn("re-fetching", err.getvalue())
        self.assertEqual(snap["response_complete"]["id"], 20)


# ---------------------------------------------------------------------------
# 射影


class ProjectionTests(unittest.TestCase):
    def test_deleted_user_keeps_body(self):
        w: list[str] = []
        out = prflow.project_pr_comments([make_issue_comment(5, "回答です", author=None)], w)
        self.assertEqual(out[0]["author"], None)
        self.assertEqual(out[0]["body"], "回答です")
        self.assertTrue(any("author is missing" in x for x in w))

    def test_review_comment_projection_drops_extra_fields(self):
        w: list[str] = []
        out = prflow.project_review_comments(
            [make_review_comment(7, "reply", review_id=None, in_reply_to=6, line=None)], w)
        self.assertEqual(set(out[0]), {
            "id", "author", "body", "pull_request_review_id", "in_reply_to_id", "path", "line",
            "original_commit_id", "created_at", "updated_at"})
        self.assertIsNone(out[0]["pull_request_review_id"])
        self.assertEqual(out[0]["in_reply_to_id"], 6)
        self.assertEqual(w, [])

    def test_missing_id_is_error(self):
        with self.assertRaises(prflow.PrflowError):
            prflow.project_pr_comments([{"body": "x"}], [])
        with self.assertRaises(prflow.PrflowError):
            prflow.project_reviews([{"id": True, "state": "COMMENTED"}], [])

    def test_duplicate_id_is_error(self):
        with self.assertRaises(prflow.PrflowError):
            prflow.project_pr_comments([make_issue_comment(5, "a"), make_issue_comment(5, "b")], [])

    def test_wrong_type_becomes_null_with_warning(self):
        w: list[str] = []
        c = make_review_comment(7, "x")
        c["line"] = "10"
        out = prflow.project_review_comments([c], w)
        self.assertIsNone(out[0]["line"])
        self.assertTrue(any("line has unexpected type" in x for x in w))

    def test_pr_projection(self):
        w: list[str] = []
        pr = prflow.project_pr(make_pr(state="closed", merged=True, draft=False), TARGET, w)
        self.assertEqual(pr, {"number": NUM, "head_sha": SHA_A, "state": "closed", "draft": False,
                              "merged": True, "author": ACTOR, "is_cross_repository": False})
        pr = prflow.project_pr(make_pr(head_repo="fork/repo"), TARGET, w)
        self.assertTrue(pr["is_cross_repository"])
        w = []
        pr = prflow.project_pr(make_pr(head_repo=None), TARGET, w)
        self.assertIsNone(pr["is_cross_repository"])
        self.assertTrue(w)

    def test_pr_projection_errors(self):
        for mutate in [
            lambda p: p.update(number=124),
            lambda p: p["head"].update(sha=None),
            lambda p: p["head"].update(sha="abc"),
            lambda p: p.update(state="weird"),
            lambda p: p.pop("merged"),
            lambda p: p.update(draft=None),
        ]:
            pr = make_pr()
            mutate(pr)
            with self.subTest(pr=pr), self.assertRaises(prflow.PrflowError):
                prflow.project_pr(pr, TARGET, [])


# ---------------------------------------------------------------------------
# fingerprint


class FingerprintTests(unittest.TestCase):
    def snap(self, target=TARGET, actor=ACTOR, pr=None, ic=None, rv=None, rc=None):
        raw = prflow.RawData(pr or make_pr(), ic if ic is not None else [make_issue_comment(1, "a")],
                             rv if rv is not None else [make_review(10, review_body())],
                             rc if rc is not None else [make_review_comment(20, "x")])
        return prflow.build_snapshot(target, actor, copy.deepcopy(raw))

    def test_order_independent_and_stable(self):
        ic = [make_issue_comment(1, "a"), make_issue_comment(2, "b")]
        a = self.snap(ic=ic)
        b = self.snap(ic=list(reversed(ic)))
        self.assertEqual(a["fingerprint"], b["fingerprint"])
        self.assertEqual([c["id"] for c in b["pr_comments"]], [1, 2])
        self.assertRegex(a["fingerprint"], r"^[0-9a-f]{64}$")

    def test_repo_pr_actor_separation(self):
        base = self.snap()["fingerprint"]
        other_repo = prflow.Target("owner", "other", NUM)
        pr_other = make_pr()
        self.assertNotEqual(base, self.snap(target=other_repo, pr=pr_other)["fingerprint"])
        self.assertNotEqual(base, self.snap(actor="someone")["fingerprint"])
        t124 = prflow.Target(OWNER, REPO, 124)
        pr124 = make_pr()
        pr124["number"] = 124
        self.assertNotEqual(base, self.snap(target=t124, pr=pr124)["fingerprint"])

    def test_case_insensitive_repo_and_actor(self):
        base = self.snap()["fingerprint"]
        self.assertEqual(base, self.snap(actor="MAINTAINER")["fingerprint"])
        self.assertEqual(base, self.snap(target=prflow.Target("OWNER", "Repo", NUM))["fingerprint"])

    def test_detects_edit_delete_and_pr_changes(self):
        base = self.snap()["fingerprint"]
        self.assertNotEqual(base, self.snap(ic=[make_issue_comment(1, "a (edited)", updated="2026-12-11T11:00:00Z")])["fingerprint"])
        self.assertNotEqual(base, self.snap(ic=[])["fingerprint"])
        self.assertNotEqual(base, self.snap(rc=[])["fingerprint"])
        self.assertNotEqual(base, self.snap(rv=[make_review(10, review_body() + "\n")])["fingerprint"])
        self.assertNotEqual(base, self.snap(pr=make_pr(draft=True))["fingerprint"])
        self.assertNotEqual(base, self.snap(pr=make_pr(sha=SHA_B))["fingerprint"])
        self.assertNotEqual(base, self.snap(pr=make_pr(state="closed", merged=True))["fingerprint"])

    def test_ignores_unstable_fields(self):
        base = self.snap()["fingerprint"]
        pr = make_pr()
        pr["mergeable"] = True
        pr["updated_at"] = "2030-01-01T00:00:00Z"
        rv = [make_review(10, review_body())]
        rv[0]["html_url"] = "https://changed.invalid/"
        self.assertEqual(base, self.snap(pr=pr, rv=rv)["fingerprint"])

    def test_pending_review_does_not_affect_fingerprint(self):
        base = self.snap()["fingerprint"]
        rv = [make_review(10, review_body()), make_review(11, "draft", state="PENDING", submitted_at=None)]
        self.assertEqual(base, self.snap(rv=rv)["fingerprint"])


# ---------------------------------------------------------------------------
# 取得処理


class CollectionTests(unittest.TestCase):
    def test_fetch_order(self):
        client = FakeClient(make_pr())
        prflow.collect_snapshot(client, TARGET, ACTOR)
        p = "repos/owner/repo"
        self.assertEqual(client.calls, [
            f"{p}/pulls/123", f"{p}/issues/123/comments", f"{p}/pulls/123/reviews",
            f"{p}/pulls/123/comments", f"{p}/pulls/123",
        ])

    def test_head_change_during_fetch_retries(self):
        client = FakeClient([make_pr(SHA_A), make_pr(SHA_B), make_pr(SHA_B), make_pr(SHA_B)])
        with redirect_stderr(io.StringIO()) as err:
            snap = prflow.collect_snapshot(client, TARGET, ACTOR)
        self.assertEqual(snap["pr"]["head_sha"], SHA_B)
        self.assertEqual(len(client.calls), 10)
        self.assertIn("retrying", err.getvalue())

    def test_state_or_draft_change_retries(self):
        client = FakeClient([make_pr(), make_pr(draft=True), make_pr(draft=True), make_pr(draft=True)])
        with redirect_stderr(io.StringIO()):
            snap = prflow.collect_snapshot(client, TARGET, ACTOR)
        self.assertTrue(snap["pr"]["draft"])

    def test_persistent_change_is_error(self):
        prs = [make_pr("%040x" % i) for i in range(10)]
        client = FakeClient(prs)
        with redirect_stderr(io.StringIO()), self.assertRaises(prflow.PrflowError):
            prflow.collect_snapshot(client, TARGET, ACTOR)
        self.assertEqual(len(client.calls), 15)  # 初回 + 追加2回

    def test_declaration_triggers_one_refetch(self):
        # 宣言検出後の再取得で、宣言より前に投稿された回答も取り込まれることを確認する。
        client = FakeClient(make_pr(), reviews=[make_review(10, review_body(verdict="要修正"))])
        client.routes["repos/owner/repo/issues/123/comments"] = [
            [], [make_issue_comment(1, "回答: 修正しました")]]
        seen = []

        def finder(evaluation, **kw):
            seen.append(evaluation.output["id"])
            return {"source": "test", "id": 99, "review_id": 10, "head_sha": SHA_A}

        with redirect_stderr(io.StringIO()):
            snap = prflow.collect_snapshot(client, TARGET, ACTOR, declaration_finder=finder)
        self.assertEqual(len(client.calls), 10)
        self.assertEqual(seen, [10, 10])
        self.assertEqual([c["body"] for c in snap["pr_comments"]], ["回答: 修正しました"])
        self.assertEqual(snap["response_complete"]["id"], 99)

    def test_declaration_not_checked_when_latest_invalid(self):
        client = FakeClient(make_pr(), reviews=[make_review(10, review_body(verdict="?"))])
        finder = mock.Mock(return_value={"id": 1})
        snap = prflow.collect_snapshot(client, TARGET, ACTOR, declaration_finder=finder)
        finder.assert_not_called()
        self.assertIsNone(snap["response_complete"])

    def test_default_finder_returns_null(self):
        client = FakeClient(make_pr(), reviews=[make_review(10, review_body())])
        snap = prflow.collect_snapshot(client, TARGET, ACTOR)
        self.assertIsNone(snap["response_complete"])
        self.assertEqual(len(client.calls), 5)


# ---------------------------------------------------------------------------
# gh 呼び出し


def completed(stdout: Any = b"", returncode: int = 0, stderr: bytes = b""):
    if not isinstance(stdout, bytes):
        stdout = json.dumps(stdout, ensure_ascii=False).encode("utf-8")
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class GhClientTests(unittest.TestCase):
    def test_object_command(self):
        with mock.patch("subprocess.run", return_value=completed({"a": 1})) as run:
            self.assertEqual(prflow.GhClient().get_object("repos/o/r/pulls/1"), {"a": 1})
        cmd = run.call_args.args[0]
        self.assertEqual(cmd, ["gh", "api", "--hostname", "github.com", "--method", "GET", "repos/o/r/pulls/1"])
        kw = run.call_args.kwargs
        self.assertIs(kw["shell"], False)
        self.assertEqual(kw["timeout"], 30)
        self.assertEqual(kw["stdin"], subprocess.DEVNULL)

    def test_list_paginates_and_flattens(self):
        pages = [[{"id": 1}, {"id": 2}], [{"id": 3, "body": "日本語"}]]
        with mock.patch("subprocess.run", return_value=completed(pages)) as run:
            items = prflow.GhClient().get_list("repos/o/r/pulls/1/reviews")
        self.assertEqual([i["id"] for i in items], [1, 2, 3])
        self.assertEqual(items[2]["body"], "日本語")
        cmd = run.call_args.args[0]
        self.assertIn("--paginate", cmd)
        self.assertIn("--slurp", cmd)
        self.assertEqual(cmd[-1], "repos/o/r/pulls/1/reviews?per_page=100")
        self.assertEqual(cmd[cmd.index("--method") + 1], "GET")

    def test_empty_list(self):
        with mock.patch("subprocess.run", return_value=completed([[]])):
            self.assertEqual(prflow.GhClient().get_list("x"), [])

    def test_failures(self):
        cases = [
            completed(returncode=1, stderr=b"HTTP 404: Not Found"),
            completed(b"not json"),
            completed(b"\xff\xfe"),
            completed({"not": "a list"}),
            completed([{"id": 1}]),           # slurp でないページ構造
            completed([[{"id": 1}], {"x": 1}]),  # ページ欠落・不正
            completed([[1, 2]]),
        ]
        for result in cases:
            with self.subTest(result=result.stdout[:30]), \
                    mock.patch("subprocess.run", return_value=result), \
                    self.assertRaises(prflow.PrflowError):
                prflow.GhClient().get_list("x")

    def test_object_must_be_object(self):
        with mock.patch("subprocess.run", return_value=completed([1])), \
                self.assertRaises(prflow.PrflowError):
            prflow.GhClient().get_object("x")

    def test_timeout_and_missing_gh(self):
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("gh", 30)), \
                self.assertRaisesRegex(prflow.PrflowError, "timed out"):
            prflow.GhClient().get_object("x")
        with mock.patch("subprocess.run", side_effect=FileNotFoundError()), \
                self.assertRaisesRegex(prflow.PrflowError, "not found"):
            prflow.GhClient().get_object("x")


# ---------------------------------------------------------------------------
# CLI


class MainTests(unittest.TestCase):
    URL = "https://github.com/owner/repo/pull/123"

    def run_main(self, argv, client=None):
        out = io.TextIOWrapper(io.BytesIO(), encoding="cp932")  # Windows 既定エンコーディングを模擬
        err = io.StringIO()
        with mock.patch.object(sys, "stdout", out), redirect_stderr(err):
            try:
                code = prflow.main(argv, client=client)
            except SystemExit as e:
                code = e.code
        out.flush()
        return code, out.buffer.getvalue().decode("utf-8"), err.getvalue()

    def test_status_outputs_utf8_json(self):
        client = FakeClient(make_pr(), issue_comments=[make_issue_comment(1, "日本語の回答 🎉")],
                            reviews=[make_review(10, review_body())])
        code, out, err = self.run_main(["status", self.URL, "--actor", ACTOR], client)
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(list(data), [
            "schema_version", "repository", "actor", "pr", "latest_protocol_review",
            "response_complete", "reviews", "review_comments", "pr_comments", "warnings", "fingerprint"])
        self.assertEqual(data["pr_comments"][0]["body"], "日本語の回答 🎉")
        self.assertEqual(data["latest_protocol_review"]["verdict"], "lgtm")
        self.assertEqual(err, "")

    def test_closed_merged_draft_are_normal_results(self):
        for pr in [make_pr(state="closed"), make_pr(state="closed", merged=True), make_pr(draft=True)]:
            with self.subTest(pr=(pr["state"], pr["merged"], pr["draft"])):
                code, out, _ = self.run_main(["status", self.URL, "--actor", ACTOR], FakeClient(pr))
                self.assertEqual(code, 0)
                data = json.loads(out)["pr"]
                self.assertEqual((data["state"], data["merged"], data["draft"]),
                                 (pr["state"], pr["merged"], pr["draft"]))

    def test_fetch_error_exit_2(self):
        class Failing:
            def get_object(self, path):
                raise prflow.PrflowError("boom")

            get_list = get_object

        code, out, err = self.run_main(["status", self.URL, "--actor", ACTOR], Failing())
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("boom", err)

    def test_argument_errors_exit_2(self):
        for argv in [
            ["status", self.URL],
            ["status", "https://example.com/o/r/pull/1", "--actor", ACTOR],
            ["status", self.URL, "--actor", "bad name"],
            ["wait", self.URL, "--actor", ACTOR],
            [],
        ]:
            with self.subTest(argv=argv):
                code, out, _ = self.run_main(argv, FakeClient(make_pr()))
                self.assertEqual(code, 2)
                self.assertEqual(out, "")

    def test_version(self):
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out), self.assertRaises(SystemExit) as cm:
            prflow.main(["--version"])
        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(out.getvalue().strip(), f"prflow {prflow.__version__}")

    def test_keyboard_interrupt(self):
        class Interrupted:
            def get_object(self, path):
                raise KeyboardInterrupt

            get_list = get_object

        code, out, _ = self.run_main(["status", self.URL, "--actor", ACTOR], Interrupted())
        self.assertEqual(code, 130)
        self.assertEqual(out, "")


if __name__ == "__main__":
    unittest.main()
