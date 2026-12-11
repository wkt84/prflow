#!/usr/bin/env python3
"""prflow: GitHub PR のレビュー状態を読み取り専用で要約する CLI（status-only MVP）。

設計: prflow-design-v0.5。gh の REST GET のみを使い、標準ライブラリだけで動作する。
stdout には JSON のみを出力し、診断は stderr に出す。
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Callable, Protocol

SCHEMA_VERSION = 1
GH_TIMEOUT_SECONDS = 30
MAX_EXTRA_ROUNDS = 2  # 取得中に PR が変化した場合の追加取得回数
PER_PAGE = 100

EXIT_OK = 0
EXIT_ERROR = 2
EXIT_INTERRUPTED = 130

PROTOCOL_HEADERS = ("Codex review", "Codex re-review")
TARGET_LINE_RE = re.compile(r"対象: ([0-9a-f]{40})")
VERDICT_LINES = {"判定: LGTM": "lgtm", "判定: 要修正": "changes_required"}

PR_URL_RE = re.compile(
    r"https://github\.com/"
    r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/"
    r"(?P<repo>[A-Za-z0-9._-]{1,100})/"
    r"pull/(?P<number>[1-9][0-9]{0,9})/?"
)
ACTOR_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")


class PrflowError(Exception):
    """取得・解析の失敗。終了コード 2 になる。"""


# ---------------------------------------------------------------------------
# 引数


@dataclass(frozen=True)
class Target:
    owner: str
    repo: str
    number: int

    @property
    def repository(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def api_prefix(self) -> str:
        return f"repos/{self.owner}/{self.repo}"


def parse_pr_url(url: str) -> Target:
    m = PR_URL_RE.fullmatch(url)
    if not m or m.group("repo") in (".", ".."):
        raise ValueError(
            f"not a github.com pull request URL: {url!r} "
            "(expected https://github.com/OWNER/REPO/pull/NUMBER)"
        )
    return Target(m.group("owner"), m.group("repo"), int(m.group("number")))


def validate_actor(actor: str) -> str:
    if not ACTOR_RE.fullmatch(actor):
        raise ValueError(f"invalid GitHub account name for --actor: {actor!r}")
    return actor


# ---------------------------------------------------------------------------
# gh による REST GET


class Client(Protocol):
    def get_object(self, path: str) -> dict[str, Any]: ...

    def get_list(self, path: str) -> list[dict[str, Any]]: ...


def _brief(data: bytes, limit: int = 500) -> str:
    text = " ".join(data.decode("utf-8", errors="replace").split())
    return text if len(text) <= limit else text[:limit] + " ..."


class GhClient:
    """gh api を REST GET 専用で呼び出す。"""

    def __init__(self, gh: str = "gh", timeout: float = GH_TIMEOUT_SECONDS) -> None:
        self.gh = gh
        self.timeout = timeout

    def _run(self, path: str, extra: list[str]) -> Any:
        cmd = [self.gh, "api", "--hostname", "github.com", "--method", "GET", *extra, path]
        env = dict(os.environ, GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", NO_COLOR="1")
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=self.timeout,
                shell=False,
                env=env,
            )
        except FileNotFoundError:
            raise PrflowError(f"gh executable not found: {self.gh!r}") from None
        except subprocess.TimeoutExpired:
            raise PrflowError(f"gh api timed out after {self.timeout}s: GET {path}") from None
        if proc.returncode != 0:
            raise PrflowError(
                f"gh api failed (exit {proc.returncode}): GET {path}: {_brief(proc.stderr)}"
            )
        try:
            return json.loads(proc.stdout.decode("utf-8"))
        except UnicodeDecodeError:
            raise PrflowError(f"gh api returned non-UTF-8 output: GET {path}") from None
        except json.JSONDecodeError as e:
            raise PrflowError(f"gh api returned invalid JSON: GET {path}: {e}") from None

    def get_object(self, path: str) -> dict[str, Any]:
        data = self._run(path, [])
        if not isinstance(data, dict):
            raise PrflowError(f"expected a JSON object: GET {path}")
        return data

    def get_list(self, path: str) -> list[dict[str, Any]]:
        sep = "&" if "?" in path else "?"
        full = f"{path}{sep}per_page={PER_PAGE}"
        pages = self._run(full, ["--paginate", "--slurp"])
        if not isinstance(pages, list):
            raise PrflowError(f"expected an array of pages: GET {full}")
        items: list[dict[str, Any]] = []
        for i, page in enumerate(pages):
            if not isinstance(page, list):
                raise PrflowError(f"page {i + 1} is not a JSON array: GET {full}")
            for item in page:
                if not isinstance(item, dict):
                    raise PrflowError(f"page {i + 1} contains a non-object item: GET {full}")
                items.append(item)
        return items


# ---------------------------------------------------------------------------
# 射影


def _require_id(obj: dict[str, Any], kind: str) -> int:
    v = obj.get("id")
    if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
        raise PrflowError(f"{kind} without a valid id in API response")
    return v


def _field(
    obj: dict[str, Any],
    key: str,
    typ: type | tuple[type, ...],
    where: str,
    warnings: list[str],
    *,
    optional: bool = False,
) -> Any:
    """型が合わない・欠損している値は null にし、必要なら warnings に記録する。"""
    v = obj.get(key)
    if v is None:
        if not optional:
            warnings.append(f"{where}: {key} is missing")
        return None
    if isinstance(v, bool) and typ is not bool:
        ok = False
    else:
        ok = isinstance(v, typ)
    if not ok:
        warnings.append(f"{where}: {key} has unexpected type")
        return None
    return v


def _author(obj: dict[str, Any], where: str, warnings: list[str]) -> str | None:
    user = obj.get("user")
    if isinstance(user, dict) and isinstance(user.get("login"), str):
        return user["login"]
    warnings.append(f"{where}: author is missing (deleted user?)")
    return None


def project_pr(raw: dict[str, Any], target: Target, warnings: list[str]) -> dict[str, Any]:
    number = raw.get("number")
    if number != target.number:
        raise PrflowError(f"PR response number {number!r} does not match #{target.number}")
    head = raw.get("head")
    head_sha = head.get("sha") if isinstance(head, dict) else None
    if not isinstance(head_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", head_sha):
        raise PrflowError("PR response has no valid head SHA")
    state = raw.get("state")
    if state not in ("open", "closed"):
        raise PrflowError(f"PR response has unexpected state {state!r}")
    draft = raw.get("draft")
    merged = raw.get("merged")
    if not isinstance(draft, bool) or not isinstance(merged, bool):
        raise PrflowError("PR response lacks boolean draft/merged")

    where = f"pr #{target.number}"
    base = raw.get("base")
    base_repo = base.get("repo") if isinstance(base, dict) else None
    base_name = base_repo.get("full_name") if isinstance(base_repo, dict) else None
    head_repo = head.get("repo") if isinstance(head, dict) else None
    head_name = head_repo.get("full_name") if isinstance(head_repo, dict) else None
    if isinstance(base_name, str) and base_name.lower() != target.repository.lower():
        warnings.append(f"{where}: base repository is {base_name} (renamed or redirected?)")
    if isinstance(head_name, str) and isinstance(base_name, str):
        cross: bool | None = head_name.lower() != base_name.lower()
    else:
        cross = None
        warnings.append(f"{where}: head/base repository unknown (deleted fork?)")

    return {
        "number": target.number,
        "head_sha": head_sha,
        "state": state,
        "draft": draft,
        "merged": merged,
        "author": _author(raw, where, warnings),
        "is_cross_repository": cross,
    }


def project_reviews(raw: list[dict[str, Any]], warnings: list[str]) -> list[dict[str, Any]]:
    out = []
    for obj in raw:
        # PENDING（未提出）は必須フィールド検証の前に除外する。
        if obj.get("state") == "PENDING":
            continue
        rid = _require_id(obj, "review")
        where = f"review {rid}"
        out.append({
            "id": rid,
            "author": _author(obj, where, warnings),
            "body": _field(obj, "body", str, where, warnings, optional=True),
            "state": _field(obj, "state", str, where, warnings),
            "commit_id": _field(obj, "commit_id", str, where, warnings),
            "submitted_at": _field(obj, "submitted_at", str, where, warnings),
        })
    return _sorted_unique(out, "reviews")


def project_review_comments(raw: list[dict[str, Any]], warnings: list[str]) -> list[dict[str, Any]]:
    out = []
    for obj in raw:
        cid = _require_id(obj, "review comment")
        where = f"review comment {cid}"
        out.append({
            "id": cid,
            "author": _author(obj, where, warnings),
            "body": _field(obj, "body", str, where, warnings),
            "pull_request_review_id": _field(obj, "pull_request_review_id", int, where, warnings, optional=True),
            "in_reply_to_id": _field(obj, "in_reply_to_id", int, where, warnings, optional=True),
            "path": _field(obj, "path", str, where, warnings),
            "line": _field(obj, "line", int, where, warnings, optional=True),
            "original_commit_id": _field(obj, "original_commit_id", str, where, warnings),
            "created_at": _field(obj, "created_at", str, where, warnings),
            "updated_at": _field(obj, "updated_at", str, where, warnings),
        })
    return _sorted_unique(out, "review comments")


def project_pr_comments(raw: list[dict[str, Any]], warnings: list[str]) -> list[dict[str, Any]]:
    out = []
    for obj in raw:
        cid = _require_id(obj, "PR comment")
        where = f"pr comment {cid}"
        out.append({
            "id": cid,
            "author": _author(obj, where, warnings),
            "body": _field(obj, "body", str, where, warnings),
            "created_at": _field(obj, "created_at", str, where, warnings),
            "updated_at": _field(obj, "updated_at", str, where, warnings),
        })
    return _sorted_unique(out, "PR comments")


def _sorted_unique(items: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    items.sort(key=lambda x: x["id"])
    for a, b in zip(items, items[1:]):
        if a["id"] == b["id"]:
            raise PrflowError(f"duplicate id {a['id']} in {kind} (inconsistent pagination)")
    return items


# ---------------------------------------------------------------------------
# 判定レビュー（§5.1）


def body_lines(body: str) -> list[str]:
    """改行を LF に正規化し、各行の末尾空白を除去する。"""
    return [line.rstrip() for line in body.replace("\r\n", "\n").replace("\r", "\n").split("\n")]


def has_protocol_header(body: Any) -> bool:
    return isinstance(body, str) and body_lines(body)[0] in PROTOCOL_HEADERS


def parse_timestamp(value: Any) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        ts = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo is not None else None


def review_order_key(review: dict[str, Any]) -> tuple[dt.datetime, int] | None:
    """(submitted_at, 数値 ID)。submitted_at が不明なら None。"""
    ts = parse_timestamp(review.get("submitted_at"))
    return None if ts is None else (ts, review["id"])


def validate_protocol_review(review: dict[str, Any]) -> tuple[str, list[str]]:
    """候補レビューの書式と SHA を検証する。戻り値は (verdict, problems)。"""
    lines = body_lines(review["body"])
    problems = []
    m = TARGET_LINE_RE.fullmatch(lines[1]) if len(lines) > 1 else None
    if not m:
        problems.append("line 2 is not '対象: <40-char lowercase SHA>'")
    nonempty = [line for line in lines if line]
    verdict = VERDICT_LINES.get(nonempty[-1]) if len(nonempty) >= 3 else None
    if verdict is None:
        problems.append("last non-empty line is not '判定: LGTM' or '判定: 要修正'")
    commit_id = review.get("commit_id")
    if commit_id is None:
        problems.append("API commit_id is missing")
    elif m and m.group(1) != commit_id:
        problems.append("body SHA does not match API commit_id")
    if problems:
        return "unknown", problems
    assert verdict is not None
    return verdict, []


@dataclass
class ProtocolEvaluation:
    """最新判定レビューの評価結果。output は JSON の latest_protocol_review。"""

    review: dict[str, Any] | None  # 検証済みの最新候補（有効な場合のみ）
    output: dict[str, Any] | None

    @property
    def valid(self) -> bool:
        return self.output is not None and self.output["verdict"] != "unknown"


def evaluate_latest_protocol_review(
    reviews: list[dict[str, Any]], actor: str, head_sha: str, warnings: list[str]
) -> ProtocolEvaluation:
    actor_l = actor.lower()
    definite: list[tuple[tuple[dt.datetime, int], dict[str, Any]]] = []
    uncertain: list[tuple[tuple[dt.datetime, int] | None, dict[str, Any]]] = []

    for r in reviews:
        if not has_protocol_header(r["body"]):
            continue
        author = r["author"]
        trusted = None if author is None else author.lower() == actor_l
        if trusted is False:
            warnings.append(f"review {r['id']}: protocol header from untrusted author {author!r} ignored")
            continue
        state = r["state"]
        commented = None if state is None else state == "COMMENTED"
        if commented is False:
            warnings.append(f"review {r['id']}: protocol header in {state} review ignored")
            continue
        key = review_order_key(r)
        if trusted and commented and key is not None:
            definite.append((key, r))
        else:
            uncertain.append((key, r))

    latest = max(definite, key=lambda x: x[0]) if definite else None
    blocking = [
        r["id"] for key, r in uncertain
        if key is None or latest is None or key > latest[0]
    ]
    if blocking:
        warnings.append(
            "cannot determine the latest protocol review: author/state/submitted_at "
            f"unknown for review(s) {blocking}"
        )
        return ProtocolEvaluation(None, {
            "id": None, "commit_id": None, "verdict": "unknown", "current_head": None,
        })
    if latest is None:
        return ProtocolEvaluation(None, None)

    review = latest[1]
    verdict, problems = validate_protocol_review(review)
    if problems:
        warnings.append(f"latest protocol review {review['id']} is invalid: " + "; ".join(problems))
    commit_id = review["commit_id"]
    return ProtocolEvaluation(
        review if not problems else None,
        {
            "id": review["id"],
            "commit_id": commit_id,
            "verdict": verdict,
            "current_head": commit_id is not None and commit_id == head_sha,
        },
    )


# ---------------------------------------------------------------------------
# 回答完了宣言（§5.2 / §5.3）


DeclarationFinder = Callable[..., "dict[str, Any] | None"]


def find_response_complete(
    evaluation: ProtocolEvaluation,
    *,
    pr: dict[str, Any],
    reviews: list[dict[str, Any]],
    pr_comments: list[dict[str, Any]],
    actor: str,
    warnings: list[str],
) -> dict[str, Any] | None:
    """有効な回答完了宣言を返す。

    完了宣言の方式（COMMENT レビュー / 通常コメント）は §8 の実機実験で決めてから
    実装する。それまでは常に宣言なし（None）を返す。
    """
    return None


# ---------------------------------------------------------------------------
# fingerprint・スナップショット


def compute_fingerprint(
    target: Target,
    actor: str,
    pr: dict[str, Any],
    reviews: list[dict[str, Any]],
    review_comments: list[dict[str, Any]],
    pr_comments: list[dict[str, Any]],
) -> str:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "repository": target.repository.lower(),
        "pr_number": target.number,
        "actor": actor.lower(),
        "pr": {k: pr[k] for k in ("head_sha", "state", "draft", "merged")},
        "reviews": sorted(reviews, key=lambda x: x["id"]),
        "review_comments": sorted(review_comments, key=lambda x: x["id"]),
        "pr_comments": sorted(pr_comments, key=lambda x: x["id"]),
    }
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class RawData:
    pr: dict[str, Any]
    pr_comments: list[dict[str, Any]]
    reviews: list[dict[str, Any]]
    review_comments: list[dict[str, Any]]


def build_snapshot(
    target: Target,
    actor: str,
    raw: RawData,
    declaration_finder: DeclarationFinder = find_response_complete,
) -> dict[str, Any]:
    warnings: list[str] = []
    pr = project_pr(raw.pr, target, warnings)
    reviews = project_reviews(raw.reviews, warnings)
    review_comments = project_review_comments(raw.review_comments, warnings)
    pr_comments = project_pr_comments(raw.pr_comments, warnings)

    evaluation = evaluate_latest_protocol_review(reviews, actor, pr["head_sha"], warnings)
    response_complete = None
    if evaluation.valid:
        # 最新判定候補が不正・不明なら宣言はすべて無効。
        response_complete = declaration_finder(
            evaluation, pr=pr, reviews=reviews, pr_comments=pr_comments,
            actor=actor, warnings=warnings,
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "repository": target.repository,
        "actor": actor,
        "pr": pr,
        "latest_protocol_review": evaluation.output,
        "response_complete": response_complete,
        "reviews": reviews,
        "review_comments": review_comments,
        "pr_comments": pr_comments,
        "warnings": warnings,
        "fingerprint": compute_fingerprint(target, actor, pr, reviews, review_comments, pr_comments),
    }


def _pr_key(pr: dict[str, Any]) -> tuple[Any, ...]:
    head = pr.get("head")
    return (
        head.get("sha") if isinstance(head, dict) else None,
        pr.get("state"),
        pr.get("draft"),
        pr.get("merged"),
    )


def fetch_round(client: Client, target: Target) -> RawData:
    """PR → 通常コメント → レビュー → 行コメント → PR の順で取得する。

    最初と最後の PR の HEAD・state・draft・merged が一致するまで追加で最大
    MAX_EXTRA_ROUNDS 回取り直す。
    """
    p = target.api_prefix
    n = target.number
    for attempt in range(1 + MAX_EXTRA_ROUNDS):
        if attempt:
            log(f"PR changed during fetch; retrying ({attempt}/{MAX_EXTRA_ROUNDS})")
        first = client.get_object(f"{p}/pulls/{n}")
        pr_comments = client.get_list(f"{p}/issues/{n}/comments")
        reviews = client.get_list(f"{p}/pulls/{n}/reviews")
        review_comments = client.get_list(f"{p}/pulls/{n}/comments")
        last = client.get_object(f"{p}/pulls/{n}")
        if _pr_key(first) == _pr_key(last):
            return RawData(last, pr_comments, reviews, review_comments)
    raise PrflowError("PR head/state kept changing during fetch; giving up")


def collect_snapshot(
    client: Client,
    target: Target,
    actor: str,
    declaration_finder: DeclarationFinder = find_response_complete,
) -> dict[str, Any]:
    snapshot = build_snapshot(target, actor, fetch_round(client, target), declaration_finder)
    if snapshot["response_complete"] is not None:
        # 宣言より前に投稿された回答が取得結果から漏れないよう、検出後に必ず取り直す。
        log("response-complete marker detected; re-fetching")
        snapshot = build_snapshot(target, actor, fetch_round(client, target), declaration_finder)
    return snapshot


# ---------------------------------------------------------------------------
# CLI


def log(message: str) -> None:
    print(f"prflow: {message}", file=sys.stderr)


def _write_json(data: dict[str, Any]) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        sys.stdout.flush()
        buffer.write(text.encode("utf-8"))
        buffer.flush()
    else:
        sys.stdout.write(text)
        sys.stdout.flush()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="prflow", description="Read-only GitHub PR review status for agent collaboration."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    status = sub.add_parser("status", help="print a JSON snapshot of the PR review state")
    status.add_argument("pr_url", help="https://github.com/OWNER/REPO/pull/NUMBER")
    status.add_argument("--actor", required=True, help="trusted GitHub account name (case-insensitive)")
    return parser


def main(argv: list[str] | None = None, client: Client | None = None) -> int:
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(errors="backslashreplace")
    parser = build_parser()
    args = parser.parse_args(argv)  # 引数エラーは argparse が終了コード 2 で終了する
    try:
        target = parse_pr_url(args.pr_url)
        actor = validate_actor(args.actor)
    except ValueError as e:
        parser.error(str(e))
    try:
        snapshot = collect_snapshot(client or GhClient(), target, actor)
        _write_json(snapshot)
    except PrflowError as e:
        log(f"error: {e}")
        return EXIT_ERROR
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
