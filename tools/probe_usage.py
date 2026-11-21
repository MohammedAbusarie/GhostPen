import json, sys, httpx
sys.path.insert(0,"src")
from aesp.providers.wire_envelope import EnvelopeCodec
cookie = "__Secure-better-auth.session_token=" + sys.argv[1]
h = {"User-Agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36",
     "Accept":"application/json","Referer":"https://stealthwriter.ai/dashboard/humanizer",
     "Origin":"https://stealthwriter.ai","Cookie":cookie}
r = httpx.get("https://stealthwriter.ai/api/usage", headers=h, timeout=30)
print("GET /api/usage", r.status_code)
print(json.dumps(EnvelopeCodec().decode(r.json()), indent=2)[:1200])
s = httpx.get("https://stealthwriter.ai/api/auth/get-session", headers=h, timeout=30).json()
print("\nsession user:", (s or {}).get("user",{}).get("email"), "| expires:", (s or {}).get("session",{}).get("expiresAt"))
