"""20 sequential turns (max_tokens 8) in one conversation through the local
gateway; DynamoDB time per turn comes from the gateway's conversation_turn
log (load_ms = history Query, save_ms = metadata update + 2 message puts)."""
import os, sys, time, httpx
url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
h = {"Authorization": "Bearer " + os.environ["API_KEY"]}
with httpx.Client(timeout=120, headers=h) as c:
    cid = c.post(url + "/v1/conversations", json={"title": "overhead"}).json()["id"]
    for i in range(20):
        t = time.time()
        r = c.post(url + "/v1/conversations/{}/messages".format(cid),
                   json={"content": "Turn {}: reply with one word.".format(i), "max_tokens": 8})
        print(i, r.status_code, r.json().get("history_messages"), r.json().get("history_trimmed"),
              round((time.time() - t) * 1000))
    got = c.get(url + "/v1/conversations/" + cid).json()
    print("stored messages:", len(got["messages"]), "message_count:", got["message_count"])
    print("delete:", c.delete(url + "/v1/conversations/" + cid).status_code,
          "then GET:", c.get(url + "/v1/conversations/" + cid).status_code)
