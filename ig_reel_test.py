#!/usr/bin/env python3
"""
Instagram Reels publishing test for @velogripmtb.

Default (no flags): checks the token and account only. Publishes nothing.
    python3 ig_reel_test.py

Publish a test reel (goes live on the account):
    python3 ig_reel_test.py --publish test.mp4 --caption "בדיקה"

Reads IG_ACCESS_TOKEN and IG_USER_ID from .env next to this script
(or from the environment). Needs only `requests`.
"""
import argparse
import os
import sys
import time
from pathlib import Path

import requests

API_VERSION = "v25.0"
GRAPH = f"https://graph.facebook.com/{API_VERSION}"
RUPLOAD = f"https://rupload.facebook.com/ig-api-upload/{API_VERSION}"


def load_env():
    env_file = Path(__file__).with_name(".env")
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    token = os.environ.get("IG_ACCESS_TOKEN")
    ig_id = os.environ.get("IG_USER_ID")
    if not token or not ig_id:
        sys.exit("Missing IG_ACCESS_TOKEN or IG_USER_ID in .env / environment")
    return token, ig_id


def api(method, url, token, **kwargs):
    headers = kwargs.pop("headers", {})
    headers["Authorization"] = f"Bearer {token}"
    r = requests.request(method, url, headers=headers, timeout=120, **kwargs)
    data = r.json() if r.content else {}
    if r.status_code >= 400 or "error" in data:
        err = data.get("error", data)
        sys.exit(f"API error ({r.status_code}): {err}")
    return data


def check(token, ig_id):
    print("== Account ==")
    acc = api("GET", f"{GRAPH}/{ig_id}", token,
              params={"fields": "username,name,media_count"})
    print(f"  @{acc.get('username')}  ({acc.get('media_count', 0)} posts)")

    print("== Publishing quota (24h) ==")
    lim = api("GET", f"{GRAPH}/{ig_id}/content_publishing_limit", token,
              params={"fields": "quota_usage,config"})
    row = (lim.get("data") or [{}])[0]
    total = row.get("config", {}).get("quota_total", "?")
    print(f"  used {row.get('quota_usage', 0)} / {total}")
    print("OK - token works and can see the account.")


def publish(token, ig_id, video_path, caption):
    video = Path(video_path)
    if not video.exists():
        sys.exit(f"File not found: {video}")
    size = video.stat().st_size
    print(f"== Uploading {video.name} ({size / 1e6:.1f} MB) ==")

    # 1. Create a resumable REELS container
    container = api("POST", f"{GRAPH}/{ig_id}/media", token, data={
        "media_type": "REELS",
        "upload_type": "resumable",
        "caption": caption,
        "share_to_feed": "true",
    })
    cid = container["id"]
    print(f"  container {cid}")

    # 2. Upload the bytes straight to Meta (no public URL needed)
    with video.open("rb") as f:
        r = requests.post(f"{RUPLOAD}/{cid}", data=f, timeout=600, headers={
            "Authorization": f"OAuth {token}",
            "offset": "0",
            "file_size": str(size),
        })
    if r.status_code >= 400:
        sys.exit(f"Upload failed ({r.status_code}): {r.text}")
    print("  uploaded")

    # 3. Wait for Instagram to process the video
    for _ in range(60):
        st = api("GET", f"{GRAPH}/{cid}", token,
                 params={"fields": "status_code,status"})
        code = st.get("status_code")
        print(f"  status: {code}")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            sys.exit(f"Processing failed: {st.get('status')}")
        time.sleep(10)
    else:
        sys.exit("Timed out waiting for processing")

    # 4. Publish
    pub = api("POST", f"{GRAPH}/{ig_id}/media_publish", token,
              data={"creation_id": cid})
    media = api("GET", f"{GRAPH}/{pub['id']}", token,
                params={"fields": "permalink"})
    print(f"Published: {media.get('permalink')}")


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--publish", metavar="VIDEO.mp4",
                   help="publish this video as a reel (goes live!)")
    p.add_argument("--caption", default="בדיקה 🚵", help="reel caption")
    args = p.parse_args()

    token, ig_id = load_env()
    check(token, ig_id)
    if args.publish:
        publish(token, ig_id, args.publish, args.caption)


if __name__ == "__main__":
    main()
