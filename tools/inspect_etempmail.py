import json
from pathlib import Path

data = json.loads(Path(".recon/browser/etempmail.json").read_text(encoding="utf-8"))
print("exchanges:", len(data["exchanges"]))
print("\n=== non-static exchanges ===")
for e in data["exchanges"]:
    url = e["url"]
    if any(x in url for x in ("_next", "assets/img", ".css", ".woff")):
        continue
    status = (e.get("response") or {}).get("status", "-")
    print(f"{status:>4} {e['method']:<6} {url[:150]}")
    post = e.get("postData")
    if post:
        print("        body:", post[:300].replace("\n", " "))

print("\n=== form actions in landing html ===")
html = Path(".recon/etempmail.html").read_text(encoding="utf-8", errors="ignore")
import re

for m in re.finditer(r"<form[^>]*>", html):
    print(" ", m.group(0)[:220])
for m in re.finditer(r'action="([^"]+)"', html):
    print("  action:", m.group(1)[:160])
print("\n=== script srcs ===")
for m in re.finditer(r'<script[^>]+src="([^"]+)"', html):
    print("  ", m.group(1)[:160])
print("\n=== fetch/ajax calls in inline js ===")
for m in re.finditer(r'(?:fetch|axios\.(?:get|post)|\.ajax)\s*\(\s*["\'`]([^"\'`]+)', html):
    print("  ", m.group(1)[:160])
