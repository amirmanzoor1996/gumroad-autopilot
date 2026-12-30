"""check | render | post [--dry-run | --draft] | boards"""
import csv, json, os, sys, urllib.request, urllib.error
from datetime import datetime, date, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import yaml

ROOT = Path(__file__).resolve().parent.parent
CFG = yaml.safe_load((ROOT / "assets/config.yaml").read_text())
FILES = {"x": "X_posts.csv", "threads": "Threads_posts.csv", "pinterest": "Pinterest_pins.csv"}
CONTENT = {n: list(csv.DictReader((ROOT / "assets" / f).open(encoding="utf-8-sig"))) for n, f in FILES.items()}
IMAGES = {p.name: p for d in ("images_part1", "images_part2") for p in (ROOT / d).glob("*.png")}
SERVICES = {"x": "twitter", "threads": "threads", "pinterest": "pinterest"}
QUEUE_CAP = 10
NOW = datetime.now(timezone.utc)
LIVE_CACHE = {}


def slots(name):
    for i, row in enumerate(CONTENT[name]):
        due = datetime.fromisoformat(f"{row['date_ET']}T{row['time_ET']}").replace(tzinfo=ZoneInfo(CFG["timezone"]))
        yield due.astimezone(timezone.utc), i, row


def is_live(url):
    """False only when Gumroad says the product page does not exist (e.g. unpublished)."""
    if url not in LIVE_CACHE:
        try:
            urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=30)
            LIVE_CACHE[url] = True
        except urllib.error.HTTPError as e:
            LIVE_CACHE[url] = e.code != 404
        except Exception:
            LIVE_CACHE[url] = True
    return LIVE_CACHE[url]


def check():
    errors = []
    for name, rows in CONTENT.items():
        errors += [f"{name} row {i}: over 280 characters" for i, r in enumerate(rows, 2) if name != "pinterest" and len(r["text"]) > 280]
    errors += [f"missing image {r['image']}" for r in CONTENT["pinterest"] if Path(r["image"]).name not in IMAGES]
    if errors:
        sys.exit("\n".join(errors))
    print("OK: " + ", ".join(f"{n} {len(r)}" for n, r in CONTENT.items()))


def render_window():
    out = ROOT / "public/pins"
    out.mkdir(parents=True, exist_ok=True)
    (ROOT / "public/index.html").write_text("media")
    for name, path in IMAGES.items():
        (out / name).write_bytes(path.read_bytes())


def api(query, variables=None):
    req = urllib.request.Request(
        "https://api.buffer.com",
        data=json.dumps({"query": query, "variables": variables or {}}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {os.environ['BUFFER_API_KEY']}",
                 "User-Agent": "social-autopilot"})
    with urllib.request.urlopen(req, timeout=60) as res:
        body = json.load(res)
    if body.get("errors"):
        raise RuntimeError(json.dumps(body["errors"]))
    return body["data"]


def channel_ids():
    found = {}
    for org in api("{ account { organizations { id } } }")["account"]["organizations"]:
        q = "query($input: ChannelsInput!) { channels(input: $input) { id service } }"
        for c in api(q, {"input": {"organizationId": org["id"]}})["channels"]:
            found.setdefault(c["service"], (org["id"], c["id"]))
    return found


def pinterest_boards(channel):
    q = """query($input: ChannelInput!) { channel(input: $input) {
             metadata { ... on PinterestMetadata { boards { id name serviceId } } } } }"""
    try:
        found = api(q, {"input": {"id": channel}})["channel"]
    except (RuntimeError, urllib.error.HTTPError) as e:
        print(f"pinterest: could not read the board list ({e})")
        return []
    return (found.get("metadata") or {}).get("boards") or []


def find_board(boards, posts=()):
    """Return the Pinterest board's serviceId (what createPost needs), or None.
    Looks at Buffer's board list, then at pins already on the channel, then at config.yaml.
    pinterest_board_id in config.yaml may be empty, a board name, its id or its serviceId."""
    wanted = str(CFG.get("pinterest_board_id") or "").strip()
    keys = [wanted.lower()] if wanted else []
    if not wanted or wanted.isdigit():
        keys.append("ai digital products")
    used = [(p.get("metadata") or {}).get("board") for p in posts]
    for group in (boards, [b for b in used if b and b.get("serviceId")]):
        for key in keys:
            for b in group:
                if key in [str(b.get(f) or "").lower() for f in ("serviceId", "id", "name")]:
                    return b["serviceId"]
        if not wanted and len({b["serviceId"] for b in group}) == 1:
            return group[0]["serviceId"]
    return wanted if wanted.isdigit() else None


def existing_posts(org, channel, pinterest=False):
    def fetch(fields):
        q = """query($input: PostsInput!, $after: String) { posts(input: $input, first: 100, after: $after) {
                 edges { node { %s } } pageInfo { hasNextPage endCursor } } }""" % fields
        flt = {"channelIds": [channel], "status": ["scheduled", "sending", "sent", "error"],
               "dueAt": {"start": (NOW - timedelta(days=1)).isoformat()}}
        nodes, after = [], None
        while True:
            page = api(q, {"input": {"organizationId": org, "filter": flt}, "after": after})["posts"]
            nodes += [e["node"] for e in page["edges"]]
            if not page["pageInfo"]["hasNextPage"]:
                return nodes
            after = page["pageInfo"]["endCursor"]

    if pinterest:
        try:
            return fetch("status dueAt text metadata { ... on PinterestPostMetadata { board { serviceId name } } }")
        except (RuntimeError, urllib.error.HTTPError) as e:
            print(f"pinterest: could not read the board of existing pins ({e})")
    return fetch("status dueAt text")


def build_input(name, channel, due, i, item, draft, board=None):
    data = {"channelId": channel, "schedulingType": "automatic", "mode": "customScheduled",
            "dueAt": due.strftime("%Y-%m-%dT%H:%M:%S.000Z")}
    if draft:
        data["saveToDraft"] = True
    if name != "pinterest":
        data["text"] = item["text"]
        return data
    base = os.environ.get("MEDIA_BASE_URL", "https://example.invalid").rstrip("/")
    data["text"] = item["text"]
    data["assets"] = [{"image": {"url": f"{base}/pins/{Path(item['image']).name}"}}]
    data["metadata"] = {"pinterest": {"boardServiceId": board or str(CFG.get("pinterest_board_id") or ""),
                                      "title": item["text"][:100], "url": item["link"]}}
    return data


CREATE = """mutation($input: CreatePostInput!) { createPost(input: $input) {
  ... on PostActionSuccess { post { id } } ... on MutationError { message } } }"""


def post(dry, draft):
    ids = {} if dry else channel_ids()
    failed = False
    for name in CFG["channels"]:
        service = SERVICES[name]
        upcoming = [s for s in slots(name) if s[0] > NOW + timedelta(minutes=15)]
        if not upcoming or upcoming[-1][0] < NOW + timedelta(days=3):
            print(f"{name}: content runs out soon, add more")
            failed = True
        taken, texts, queued, board = set(), set(), 0, None
        if not dry:
            if service not in ids:
                print(f"{name}: not connected in Buffer")
                failed = True
                continue
            posts = existing_posts(*ids[service], pinterest=name == "pinterest")
            if name == "pinterest":
                boards_found = pinterest_boards(ids[service][1])
                board = find_board(boards_found, posts)
                if not board:
                    names = ", ".join(b["name"] for b in boards_found) or "none"
                    print(f"pinterest: board not found. Boards Buffer returned: {names}")
                    failed = True
                    continue
            for p in posts:
                if name == "pinterest" and p.get("text"):
                    texts.add(p["text"].strip())
                if p["dueAt"]:
                    taken.add(datetime.fromisoformat(p["dueAt"].replace("Z", "+00:00")).replace(second=0, microsecond=0))
                queued += p["status"] == "scheduled"
                if p["status"] == "error":
                    print(f"{name}: a post failed to publish, check Buffer")
                    failed = True
        for due, i, item in upcoming:
            if queued >= (1 if draft else QUEUE_CAP):
                break
            if due in taken or item["text"].strip() in texts:
                continue
            text = item["text"] + " " + item["link"]
            link = next((w for w in text.split() if w.startswith("https://")), None)
            if link and not dry and not is_live(link):
                print(f"{name}: skipped a post, product page not found (publish it): {link}")
                failed = True
                continue
            data = build_input(name, "DRY" if dry else ids[service][1], due, i, item, draft, board)
            if dry:
                print(name, data["dueAt"], data["text"][:50].replace(chr(10), " "))
            else:
                result = api(CREATE, {"input": data})["createPost"]
                if "message" in result:
                    print(f"{name}: {result['message']}")
                    failed = True
                    break
                print(f"{name}: {'draft' if draft else 'queued'} for {data['dueAt']}")
            queued += 1
    sys.exit(1 if failed else 0)


def boards():
    """List the Pinterest boards Buffer can see."""
    ids = channel_ids()
    if "pinterest" not in ids:
        sys.exit("pinterest: not connected in Buffer")
    for board in pinterest_boards(ids["pinterest"][1]):
        print(f"BOARD: {board['name']}  ->  pinterest_board_id: {board['serviceId']}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    if cmd == "check":
        check()
    elif cmd == "render":
        check(); render_window()
    elif cmd == "boards":
        boards()
    elif cmd == "post":
        post("--dry-run" in sys.argv, "--draft" in sys.argv)
    else:
        sys.exit(__doc__)
