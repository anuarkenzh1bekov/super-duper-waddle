"""Walk through the whole product against a running stack: upload, processing, report, media, link, correction,
question, deletion. Everything goes through Caddy, as a browser would do it.

    AF_ADMIN_TOKEN=... python scripts/smoke.py --base http://localhost --video match.mp4

The video must be at least a minute long and 360p. The match it creates is deleted at the end (--keep leaves it)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import httpx

CSRF = {"x-af-csrf": "1"}


def check(ok: object, what: str, detail: object = "") -> None:
    print(("ok    " if ok else "FAIL  ") + what + (f": {detail}" if detail and not ok else ""), flush=True)
    if not ok:
        raise SystemExit(1)


def wait(what: str, get, done, timeout: float = 120.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = get()
        if done(value):
            check(True, what)
            return value
        time.sleep(1)
    check(False, what, f"not in {timeout:.0f} s, last answer: {json.dumps(value)[:600]}")


def upload(c: httpx.Client, mid: str, video: Path) -> None:
    size = video.stat().st_size
    r = c.post(f"/v1/matches/{mid}/uploads", json={"filename": video.name, "size_bytes": size})
    check(r.status_code == 201, "upload is started", r.text)
    u, parts = r.json(), []
    with video.open("rb") as f:
        for n in range(1, u["n_parts"] + 1):
            url = c.post(f"/v1/uploads/{u['upload_id']}/parts", json={"part_numbers": [n]}).json()["urls"][str(n)]
            put = httpx.put(url, content=f.read(u["part_size_bytes"]), timeout=300)
            check(put.status_code == 200, f"part {n} of {u['n_parts']} is uploaded", put.text)
            parts.append({"part_number": n, "etag": put.headers["etag"]})
    r = c.post(f"/v1/uploads/{u['upload_id']}/complete", json={"parts": parts}, timeout=300)
    check(r.status_code == 200, "upload is completed", r.text)


def follow(c: httpx.Client, run_id: str) -> list[str]:
    kinds = []
    with c.stream("GET", f"/v1/runs/{run_id}/events", timeout=180) as r:
        check(r.status_code == 200, "event stream is open", r.status_code)
        for line in r.iter_lines():
            if line.startswith("event: "):
                kinds.append(line[7:])
    return kinds


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default="http://localhost")
    ap.add_argument("--video", type=Path, required=True)
    ap.add_argument("--keep", action="store_true", help="do not delete the match")
    a = ap.parse_args()
    token = os.environ.get("AF_ADMIN_TOKEN", "")
    c = httpx.Client(base_url=a.base, headers=CSRF, timeout=30)
    guest = httpx.Client(base_url=a.base, headers=CSRF, timeout=30)

    check(c.get("/healthz").status_code == 200, "the site answers")
    for path in ("/metrics", "/readyz", "/internal/media-auth", "/v2"):
        check(guest.get(path).status_code == 404, f"{path} is not public")
    check(c.post("/v1/auth/login", json={"token": token}).status_code == 200, "admin can log in")

    r = c.post("/v1/matches", json={
        "title": "Smoke test", "sport": "football",
        "teams": [{"side": "A", "name": "Home", "is_ours": True}, {"side": "B", "name": "Away"}],
        "consent": {"terms_version": "v1", "scope": ["filming", "processing"], "accepted_by": "smoke test"}})
    check(r.status_code == 201, "match is created", r.text)
    mid = r.json()["id"]
    m = f"/v1/matches/{mid}"

    upload(c, mid, a.video)
    state = wait("video is accepted and processing starts", lambda: c.get(m).json(),
                 lambda x: x["latest_run_id"] or x["status"] == "rejected")
    check(state["videos"][0]["status"] == "ready", "video is valid", state["videos"])
    kinds = follow(c, state["latest_run_id"])
    check(kinds and kinds[-1] in ("run.finished", "run.snapshot"), "event stream ends with the run", kinds[-3:])
    wait("report is ready", lambda: c.get(m).json(), lambda x: x["status"] == "ready")
    run = c.get(f"/v1/runs/{state['latest_run_id']}").json()
    check(run.get("synthetic") is True, "run is marked as synthetic, its data is placeholder data", run)

    events = c.get(f"{m}/events", params={"limit": 500}).json()["items"]
    check(events, "events are in the report")
    check(c.get(f"{m}/summary").status_code == 200, "summary is available")
    media = c.get(f"{m}/media").json()
    r = c.get(media["video"], headers={"range": "bytes=0-9"})
    check(r.status_code == 206 and len(r.content) == 10, "video is served in ranges", (r.status_code, r.text[:300]))
    check(not [h for h in r.headers if h.startswith(("x-amz", "x-af"))], "no storage headers leak", dict(r.headers))
    # the ETag is kept by MinIO and Caddy, so a browser that asks again gets 304 and no bytes. MinIO's own answer
    # to If-None-Match is not checked by the unit tests: this line is the only proof of it.
    etag = r.headers.get("etag", "")
    check(bool(etag) and "no-cache" in r.headers.get("cache-control", ""), "video is revalidated", dict(r.headers))
    r = c.get(media["video"], headers={"if-none-match": etag})
    check(r.status_code == 304, "unchanged video answers 304", (r.status_code, r.text[:200]))
    check(c.head(media["video"]).status_code == 200, "HEAD works for video")
    check(c.get(media["viewer_index"]).status_code == 200, "index of the 2D viewer is served")
    check(guest.get(media["video"]).status_code == 401, "video is closed without a session")
    check(guest.get("/actionflow" + media["video"].removeprefix("/media")).status_code in (403, 404, 405),
          "storage is closed for reading")
    check(c.put(media["video"], content=b"x").status_code == 405, "media cannot be written")

    link = c.post(f"{m}/share-links", json={}).json()
    r = guest.get(link["path"])
    check(r.status_code == 303, "shared link opens", r.text)
    check(guest.get(media["video"], headers={"range": "bytes=0-9"}).status_code == 206, "guest of the link sees video")
    check(guest.post(f"{m}/questions", json={"text": "q"}).status_code == 403, "guest cannot ask questions")

    r = c.post(f"{m}/corrections", json={"action": "delete", "target_id": int(events[0]["event_ref"].split(":")[1])})
    check(r.status_code == 201, "correction is accepted", r.text)
    wait("metrics are recalculated", lambda: c.get(f"{m}/metrics").json(), lambda x: not x["pending_recalculation"])

    r = c.post(f"{m}/questions", json={"text": "How many shots did each team take?"})
    if r.status_code == 503:
        check(r.json()["code"] == "agent_unavailable", "questions are refused: no language model is configured")
    else:
        check(r.status_code == 202, "question is accepted", r.text)
        h = wait("question is answered", lambda: c.get(f"/v1/hypotheses/{r.json()['hypothesis_id']}").json(),
                 lambda x: x["status"] != "running", timeout=200)
        check(h["status"] == "done", "answer is good", h["error"])
        print("      " + (h["answer_text"] or ""))

    # a revoked link gets no media any more: the api is asked for every range request
    check(c.delete(f"/v1/share-links/{link['id']}").status_code == 200, "share link is revoked")
    r = guest.get(media["video"], headers={"range": "bytes=0-9"})
    check(r.status_code in (401, 403), "revoked link gets no video", (r.status_code, r.text[:200]))

    # without consent for processing nothing new is started or answered; the active runs are canceled by it
    r = c.post(f"{m}/consent/withdraw", json={"scope": ["processing"], "requested_by": "smoke test"})
    check(r.status_code == 200, "consent for processing is withdrawn", r.text)
    r = c.post(f"{m}/runs", json={})
    check(r.status_code == 422 and r.json().get("code") == "consent_required", "a new run is refused", r.text[:300])
    r = c.post(f"{m}/questions", json={"text": "How many shots did each team take?"})
    check(r.status_code >= 400 and r.json().get("code") in ("consent_required", "match_not_ready"),
          "a question is refused without consent", (r.status_code, r.text[:300]))

    if not a.keep:
        check(c.delete(m).status_code == 202, "match is deleted")
        check(c.get(media["video"]).status_code == 403, "video is closed at once")
    print("everything works")
    return 0


if __name__ == "__main__":
    sys.exit(main())
