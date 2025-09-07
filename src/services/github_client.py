# src/services/github_service.py
from __future__ import annotations

import time
import requests
from typing import Dict, Generator, Iterable, List, Optional, Tuple

from src.config import GitHubConfig


GITHUB_API_URL = "https://api.github.com/graphql"


class GitHubClient:
    """
    A thin GitHub GraphQL client tailored for:
      - Searching PRs authored by a specific user
      - Fetching detailed PR data (description, comments, reviews, commits, files)

    Notes:
      - Uses GraphQL `search` with `author:` to find *your* PRs.
      - Then calls `repository { pullRequest(number: ...) { ... } }` for full details.
      - Each connection is paginated independently (comments/reviews/threads/commits/files).
    """

    def __init__(self, cfg: GitHubConfig):
        self.cfg = cfg
        self.headers = {"Authorization": f"Bearer {cfg.token}"}

    # ---------------------------
    # Core GraphQL utilities
    # ---------------------------

    def _run_query(self, query: str, variables: Dict) -> Dict:
        """Run a GraphQL query with basic error handling + retry on 502/timeout."""
        for attempt in range(5):
            resp = requests.post(
                GITHUB_API_URL, json={"query": query, "variables": variables}, headers=self.headers, timeout=30
            )
            if resp.status_code == 200:
                data = resp.json()
                if "errors" in data:
                    raise Exception(f"GraphQL errors: {data['errors']}")
                return data["data"]

            # simple backoff on transient errors
            if resp.status_code in (502, 503, 504):
                time.sleep(1.5 * (attempt + 1))
                continue

            raise Exception(f"Query failed ({resp.status_code}): {resp.text}")

        raise Exception("Max retries exceeded for GraphQL query")

    # ---------------------------
    # Discovery: find your PRs
    # ---------------------------

    def iter_my_prs(self) -> Generator[Dict, None, None]:
        """
        Yield PR stubs (owner, name, number, title, url) for PRs authored by cfg.username.

        If cfg.repos is provided, searches each repo separately (up to pr_limit each).
        Otherwise, searches across all repos (up to pr_limit total).
        """
        if self.cfg.repos:
            for full in self.cfg.repos:
                owner, name = _split_repo(full)
                q = f"repo:{owner}/{name} is:pr author:{self.cfg.username}"
                yield from self._search_prs(q, page_size=min(self.cfg.pr_limit, 100))
        else:
            q = f"author:{self.cfg.username} is:pr"
            yield from self._search_prs(q, page_size=min(self.cfg.pr_limit, 100))

    def _search_prs(self, query_string: str, page_size: int = 50) -> Generator[Dict, None, None]:
        """
        Search PRs using the GraphQL search API with pagination.
        Yields dicts containing: owner, name, number, title, url.
        """
        query = """
        query($q: String!, $first: Int!, $after: String) {
          search(query: $q, type: ISSUE, first: $first, after: $after) {
            pageInfo { hasNextPage endCursor }
            nodes {
              __typename
              ... on PullRequest {
                number
                title
                url
                repository {
                  name
                  owner { login }
                  nameWithOwner
                }
              }
            }
          }
        }
        """
        fetched = 0
        after: Optional[str] = None

        while True:
            data = self._run_query(query, {"q": query_string, "first": min(page_size, 100), "after": after})
            search = data["search"]
            nodes = search["nodes"] or []

            for n in nodes:
                # Safety: filter only PullRequest nodes (search may return issues if mis-typed)
                if n.get("__typename") != "PullRequest":
                    continue
                repo = n["repository"]
                yield {
                    "owner": repo["owner"]["login"],
                    "name": repo["name"],
                    "number": n["number"],
                    "title": n["title"],
                    "url": n["url"],
                }
                fetched += 1
                if fetched >= self.cfg.pr_limit:
                    return

            if not search["pageInfo"]["hasNextPage"]:
                return
            after = search["pageInfo"]["endCursor"]

    # ---------------------------
    # Full PR details (with pagination per connection)
    # ---------------------------

    def fetch_pr_details(self, owner: str, name: str, number: int) -> Dict:
        """
        Fetch a PR with all relevant details:
          - core fields
          - issue comments
          - reviews (and their bodies)
          - review thread comments
          - commits (oids, messages, dates, urls)
          - changed files (paths, additions/deletions/changeType)
        """
        core = self._fetch_pr_core(owner, name, number)
        comments = self._paginate_issue_comments(owner, name, number)
        reviews = self._paginate_reviews(owner, name, number)
        review_threads = self._paginate_review_threads(owner, name, number)
        commits = self._paginate_commits(owner, name, number)
        files = self._paginate_files(owner, name, number)

        pr = {
            **core,
            "comments": comments,
            "reviews": reviews,
            "review_threads": review_threads,
            "commits": commits,
            "files": files,
        }
        return pr

    def _fetch_pr_core(self, owner: str, name: str, number: int) -> Dict:
        query = """
        query($owner: String!, $name: String!, $number: Int!) {
          repository(owner: $owner, name: $name) {
            pullRequest(number: $number) {
              number
              title
              body
              url
              state
              createdAt
              updatedAt
              mergedAt
              closedAt
              baseRefName
              headRefName
              author { login url }
              mergedBy { login url }
            }
          }
        }
        """
        data = self._run_query(query, {"owner": owner, "name": name, "number": number})
        pr = data["repository"]["pullRequest"]
        if not pr:
            raise Exception(f"PR not found: {owner}/{name}#{number}")
        pr["repository"] = {"owner": owner, "name": name}
        return pr

    def _paginate_issue_comments(self, owner: str, name: str, number: int) -> List[Dict]:
        query = """
        query($owner: String!, $name: String!, $number: Int!, $first: Int!, $after: String) {
          repository(owner: $owner, name: $name) {
            pullRequest(number: $number) {
              comments(first: $first, after: $after) {
                pageInfo { hasNextPage endCursor }
                nodes {
                  author { login url }
                  body
                  createdAt
                  url
                }
              }
            }
          }
        }
        """
        return self._accumulate_connection(query, {"owner": owner, "name": name, "number": number}, root_path=[
            "repository", "pullRequest", "comments"
        ])

    def _paginate_reviews(self, owner: str, name: str, number: int) -> List[Dict]:
        query = """
        query($owner: String!, $name: String!, $number: Int!, $first: Int!, $after: String) {
          repository(owner: $owner, name: $name) {
            pullRequest(number: $number) {
              reviews(first: $first, after: $after) {
                pageInfo { hasNextPage endCursor }
                nodes {
                  author { login url }
                  body
                  state
                  submittedAt
                  url
                }
              }
            }
          }
        }
        """
        return self._accumulate_connection(query, {"owner": owner, "name": name, "number": number}, root_path=[
            "repository", "pullRequest", "reviews"
        ])

    def _paginate_review_threads(self, owner: str, name: str, number: int) -> List[Dict]:
        # We fetch review threads (conversation on diffs). Inner comments are capped at 50 per thread here.
        query = """
        query($owner: String!, $name: String!, $number: Int!, $first: Int!, $after: String) {
          repository(owner: $owner, name: $name) {
            pullRequest(number: $number) {
              reviewThreads(first: $first, after: $after) {
                pageInfo { hasNextPage endCursor }
                nodes {
                  isResolved
                  comments(first: 50) {
                    nodes {
                      author { login url }
                      body
                      createdAt
                      url
                    }
                  }
                }
              }
            }
          }
        }
        """
        return self._accumulate_connection(query, {"owner": owner, "name": name, "number": number}, root_path=[
            "repository", "pullRequest", "reviewThreads"
        ])

    def _paginate_commits(self, owner: str, name: str, number: int) -> List[Dict]:
        query = """
        query($owner: String!, $name: String!, $number: Int!, $first: Int!, $after: String) {
          repository(owner: $owner, name: $name) {
            pullRequest(number: $number) {
              commits(first: $first, after: $after) {
                pageInfo { hasNextPage endCursor }
                nodes {
                  commit {
                    oid
                    message
                    committedDate
                    url
                  }
                }
              }
            }
          }
        }
        """
        nodes = self._accumulate_connection(query, {"owner": owner, "name": name, "number": number}, root_path=[
            "repository", "pullRequest", "commits"
        ])
        # Flatten nested structure to plain commit objects
        flat = []
        for n in nodes:
            c = n.get("commit")
            if c:
                flat.append(c)
        return flat

    def _paginate_files(self, owner: str, name: str, number: int) -> List[Dict]:
        # Changed files in the PR (path + counts). GitHub GraphQL exposes changeType/additions/deletions.
        query = """
        query($owner: String!, $name: String!, $number: Int!, $first: Int!, $after: String) {
          repository(owner: $owner, name: $name) {
            pullRequest(number: $number) {
              files(first: $first, after: $after) {
                pageInfo { hasNextPage endCursor }
                nodes {
                  path
                  additions
                  deletions
                  changeType
                }
              }
            }
          }
        }
        """
        return self._accumulate_connection(query, {"owner": owner, "name": name, "number": number}, root_path=[
            "repository", "pullRequest", "files"
        ])

    # ---------------------------
    # Generic paginator for a connection
    # ---------------------------

    def _accumulate_connection(self, query: str, base_vars: Dict, root_path: List[str], page_size: int = 100) -> List[Dict]:
        """
        Generic paginator for a connection at `root_path` (list of keys leading to the connection).
        Returns a list of nodes (as dicts).
        """
        results: List[Dict] = []
        after: Optional[str] = None

        while True:
            variables = {**base_vars, "first": min(page_size, 100), "after": after}
            data = self._run_query(query, variables)

            node = data
            for key in root_path:
                node = node[key]
            connection = node

            nodes = connection.get("nodes") or []
            results.extend(nodes)

            page_info = connection.get("pageInfo", {})
            if not page_info.get("hasNextPage"):
                break
            after = page_info.get("endCursor")

        return results


def _split_repo(full: str) -> Tuple[str, str]:
    if "/" not in full:
        raise ValueError(f"Invalid repo '{full}'. Expected 'owner/name'.")
    owner, name = full.split("/", 1)
    return owner.strip(), name.strip()
