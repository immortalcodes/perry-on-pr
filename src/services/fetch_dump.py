# src/services/create_dump.py
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Iterable, List

from src.config import GitHubConfig
from src.services.github_client import GitHubClient


OUTPUT_ROOT = Path("dumps")  # base output dir: dumps/raw/... and dumps/embeddings/...


def ensure_dirs(repo_owner: str, repo_name: str) -> Dict[str, Path]:
    repo_key = f"{repo_owner}_{repo_name}"
    raw_dir = OUTPUT_ROOT / "raw" / repo_key
    emb_dir = OUTPUT_ROOT / "embeddings" / repo_key
    raw_dir.mkdir(parents=True, exist_ok=True)
    emb_dir.mkdir(parents=True, exist_ok=True)
    return {"raw": raw_dir, "emb": emb_dir}


def dump_raw_pr(pr: Dict, raw_dir: Path) -> Path:
    number = pr["number"]
    out = raw_dir / f"pr_{number}.json"
    with out.open("w", encoding="utf-8") as f:
        json.dump(pr, f, ensure_ascii=False, indent=2)
    return out


def build_embedding_records(pr: Dict) -> List[Dict]:
    """
    Build embedding-ready records. Each record is a small self-contained text blob.
    Fields:
      - id (stable id for dedup)
      - repo
      - pr_number
      - type (overview|issue_comment|review|review_comment|commit_message|file_change)
      - author (when available)
      - created_at (when available)
      - url (source reference)
      - text (the content to embed)
    """
    repo = f"{pr['repository']['owner']}/{pr['repository']['name']}"
    number = pr["number"]
    records: List[Dict] = []

    # 1) Overview (title + body)
    overview_text = f"PR #{number}: {pr.get('title') or ''}\n\n{pr.get('body') or ''}".strip()
    if overview_text:
        records.append({
            "id": f"{repo}#PR{number}:overview",
            "repo": repo,
            "pr_number": number,
            "type": "overview",
            "author": pr.get("author", {}).get("login"),
            "created_at": pr.get("createdAt"),
            "url": pr.get("url"),
            "text": overview_text,
        })

    # 2) Issue comments (top-level conversation)
    for idx, c in enumerate(pr.get("comments", []), start=1):
        body = (c.get("body") or "").strip()
        if not body:
            continue
        records.append({
            "id": f"{repo}#PR{number}:issue_comment:{idx}",
            "repo": repo,
            "pr_number": number,
            "type": "issue_comment",
            "author": (c.get("author") or {}).get("login"),
            "created_at": c.get("createdAt"),
            "url": c.get("url"),
            "text": body,
        })

    # 3) Reviews (summary/review body)
    for idx, r in enumerate(pr.get("reviews", []), start=1):
        body = (r.get("body") or "").strip()
        if not body:
            continue
        who = (r.get("author") or {}).get("login")
        state = r.get("state")
        text = f"[{state}] Review by {who or 'unknown'}:\n{body}".strip()
        records.append({
            "id": f"{repo}#PR{number}:review:{idx}",
            "repo": repo,
            "pr_number": number,
            "type": "review",
            "author": who,
            "created_at": r.get("submittedAt"),
            "url": r.get("url"),
            "text": text,
        })

    # 4) Review thread comments (inline diff discussions)
    threads = pr.get("review_threads", [])
    rc_idx = 0
    for t_i, t in enumerate(threads, start=1):
        comments = (t.get("comments") or {}).get("nodes") or []
        for c in comments:
            body = (c.get("body") or "").strip()
            if not body:
                continue
            rc_idx += 1
            records.append({
                "id": f"{repo}#PR{number}:review_comment:{rc_idx}",
                "repo": repo,
                "pr_number": number,
                "type": "review_comment",
                "author": (c.get("author") or {}).get("login"),
                "created_at": c.get("createdAt"),
                "url": c.get("url"),
                "text": body,
            })

    # 5) Commit messages
    for idx, cm in enumerate(pr.get("commits", []), start=1):
        msg = (cm.get("message") or "").strip()
        if not msg:
            continue
        records.append({
            "id": f"{repo}#PR{number}:commit:{cm.get('oid')}",
            "repo": repo,
            "pr_number": number,
            "type": "commit_message",
            "author": None,
            "created_at": cm.get("committedDate"),
            "url": cm.get("url"),
            "text": msg,
        })

    # 6) Changed files (summary lines — helpful for search context)
    for idx, f in enumerate(pr.get("files", []), start=1):
        path = f.get("path")
        if not path:
            continue
        add = f.get("additions")
        delt = f.get("deletions")
        ct = f.get("changeType")
        text = f"Changed file: {path} (+{add}/-{delt}, {ct})"
        records.append({
            "id": f"{repo}#PR{number}:file:{idx}:{path}",
            "repo": repo,
            "pr_number": number,
            "type": "file_change",
            "author": None,
            "created_at": None,
            "url": pr.get("url"),
            "text": text,
        })

    return records


def dump_embedding_records(records: List[Dict], emb_dir: Path, pr_number: int) -> Path:
    """
    Write one NDJSON file per PR: embeddings-ready corpus.
    """
    out = emb_dir / f"pr_{pr_number}.ndjson"
    with out.open("w", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return out


def main() -> None:
    cfg = GitHubConfig()  # loads from .env by default
    client = GitHubClient(cfg)

    total = 0
    for stub in client.iter_my_prs():
        owner, name, number = stub["owner"], stub["name"], int(stub["number"])
        dirs = ensure_dirs(owner, name)

        # Fetch full details
        pr = client.fetch_pr_details(owner, name, number)

        # Raw dump
        raw_path = dump_raw_pr(pr, dirs["raw"])

        # Embedding-ready dump
        records = build_embedding_records(pr)
        emb_path = dump_embedding_records(records, dirs["emb"], pr_number=number)

        total += 1
        print(f"✅ {owner}/{name}#{number} → raw: {raw_path} | emb: {emb_path}")

    if total == 0:
        print("No PRs found for your criteria.")


if __name__ == "__main__":
    main()
