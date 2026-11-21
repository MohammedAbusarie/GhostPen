import json

with open(".recon/browser/stealth-demo.json", encoding="utf-8") as fh:
    data = json.load(fh)

for entry in data["exchanges"]:
    if "/api/scan-demo" in entry["url"]:
        print("=" * 70)
        print(entry["method"], entry["url"])
        print("-- request headers --")
        for key, value in entry["headers"].items():
            if key.lower() in {"accept-encoding", "accept-language", "content-length"}:
                continue
            print(f"   {key}: {value[:160]}")
        body = entry.get("postData") or ""
        print("-- request body --")
        print("  length:", len(body), "| preview:", body[:200])
        if isinstance(entry.get("response"), dict):
            print("-- response --")
            print("  status:", entry["response"]["status"])
            print("  body:", (entry["response"].get("body") or "")[:900])

print("\n=== every exchange ===")
for entry in data["exchanges"]:
    status = entry.get("response", {}).get("status", "-")
    print(f"{status:>4} {entry['method']:<5} {entry['url'][:140]}")
