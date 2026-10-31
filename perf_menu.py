"""One-off performance probe for the /menu page. Not part of the app."""
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

API = "http://localhost:8080/api/v1"
SITE = "http://localhost:3000"
UA = {"User-Agent": "perf-probe/1.0", "Accept-Encoding": "identity"}


def timed(url, timeout=90):
    t0 = time.perf_counter()
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            ttfb = None
            size = 0
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                if ttfb is None:
                    ttfb = time.perf_counter() - t0
                size += len(chunk)
            return {
                "url": url,
                "status": r.status,
                "ttfb": (ttfb or 0) * 1000,
                "total": (time.perf_counter() - t0) * 1000,
                "bytes": size,
                "type": r.headers.get("content-type", ""),
            }
    except urllib.error.HTTPError as e:
        return {"url": url, "status": e.code, "error": f"HTTP {e.code}", "total": (time.perf_counter() - t0) * 1000, "bytes": 0, "ttfb": 0, "type": ""}
    except Exception as e:
        return {"url": url, "status": None, "error": str(e), "total": (time.perf_counter() - t0) * 1000, "bytes": 0, "ttfb": 0, "type": ""}


def kb(n):
    return f"{n/1024:.1f} KB"


print("=" * 78)
print("1. FRONTEND PAGE")
print("=" * 78)
html = timed(f"{SITE}/menu")
print(f"GET /menu            status={html['status']} ttfb={html['ttfb']:.0f}ms total={html['total']:.0f}ms size={kb(html['bytes'])}")

body = b""
try:
    with urllib.request.urlopen(urllib.request.Request(f"{SITE}/menu", headers=UA), timeout=90) as r:
        body = r.read()
except Exception as e:
    print("  (could not re-read html:", e, ")")

text = body.decode("utf-8", "replace")
assets = sorted(set(re.findall(r'(?:src|href)="(/_next/[^"]+)"', text)))
print(f"linked _next assets: {len(assets)}")

asset_results = []
for a in assets:
    if a.endswith(".css") or ".js" in a:
        asset_results.append(timed(f"{SITE}{a}"))
js_bytes = sum(r["bytes"] for r in asset_results if ".js" in r["url"] and r["status"] == 200)
css_bytes = sum(r["bytes"] for r in asset_results if ".css" in r["url"] and r["status"] == 200)
print(f"  JS total:  {kb(js_bytes)}  ({sum(1 for r in asset_results if '.js' in r['url'] and r['status']==200)} files)")
print(f"  CSS total: {kb(css_bytes)}")

print()
print("=" * 78)
print("2. API CALLS (what fetchCatalog does)")
print("=" * 78)
cat = timed(f"{API}/categories")
print(f"GET /categories  status={cat['status']} ttfb={cat['ttfb']:.0f}ms total={cat['total']:.0f}ms size={kb(cat['bytes'])}")
prod = timed(f"{API}/products")
print(f"GET /products    status={prod['status']} ttfb={prod['ttfb']:.0f}ms total={prod['total']:.0f}ms size={kb(prod['bytes'])}")

try:
    with urllib.request.urlopen(urllib.request.Request(f"{API}/products", headers=UA), timeout=90) as r:
        products = json.loads(r.read())
except Exception as e:
    print("cannot load products:", e)
    raise SystemExit(1)

print(f"  products returned: {len(products)}")

rows = []
for p in products:
    imgs = (p.get("metadata") or {}).get("images") or []
    text_bytes = len(json.dumps(p).encode("utf-8"))
    rows.append({"name": p.get("name", "?"), "text": text_bytes, "img": imgs[0] if imgs else None})

print()
print("=" * 78)
print("3. IMAGES — direct from Supabase (cold then warm)")
print("=" * 78)
unique = []
for r in rows:
    if r["img"] and r["img"] not in unique:
        unique.append(r["img"])
print(f"unique image URLs: {len(unique)}")

cold = {}
for u in unique:
    cold[u] = timed(u)
warm = {}
for u in unique:
    warm[u] = timed(u)

ok = [u for u in unique if warm[u]["status"] == 200]
total_img_bytes = sum(warm[u]["bytes"] for u in ok)
seq_ms = sum(warm[u]["total"] for u in ok)
print(f"  all OK: {len(ok)}/{len(unique)}")
print(f"  bytes (unique): {kb(total_img_bytes)}")
print(f"  sum of per-image latency (sequential): {seq_ms:.0f} ms")
print(f"  avg per image: {seq_ms/len(ok):.0f} ms, avg size {kb(total_img_bytes/len(ok))}")
print(f"  cold avg: {sum(cold[u]['total'] for u in ok)/len(ok):.0f} ms   warm avg: {sum(warm[u]['total'] for u in ok)/len(ok):.0f} ms")

t0 = time.perf_counter()
with ThreadPoolExecutor(max_workers=6) as ex:
    par = list(ex.map(lambda u: timed(u), unique))
par_wall = (time.perf_counter() - t0) * 1000
print(f"  6-way parallel wall clock: {par_wall:.0f} ms")

print()
print("=" * 78)
print("4. IMAGES — through Next.js optimizer (what <Image> actually requests)")
print("=" * 78)
opt_rows = []
for u in unique[:6]:
    opt = f"{SITE}/_next/image?url={urllib.parse.quote(u, safe='')}&w=640&q=75"
    r = timed(opt)
    opt_rows.append((u, r))
    print(f"  {r['status']} {r['total']:7.0f}ms {kb(r['bytes']):>10}  {r['type']}")

print()
print("=" * 78)
print("5. PER-ITEM BREAKDOWN (first image per product)")
print("=" * 78)
print(f"{'product':<38} {'text':>8} {'img':>9} {'ms':>7}")
print("-" * 66)
for r in sorted(rows, key=lambda x: -(warm.get(x['img'], {}).get('total', 0) if x['img'] else 0)):
    if r["img"] and r["img"] in warm:
        w = warm[r["img"]]
        print(f"{r['name'][:37]:<38} {kb(r['text']):>8} {kb(w['bytes']):>9} {w['total']:>7.0f}")
    else:
        print(f"{r['name'][:37]:<38} {kb(r['text']):>8} {'-':>9} {'-':>7}")

print()
print("=" * 78)
print("6. ESTIMATED COLD FIRST LOAD")
print("=" * 78)
print(f"  HTML            {html['total']:8.0f} ms   {kb(html['bytes'])}")
print(f"  JS+CSS assets   {sum(r['total'] for r in asset_results):8.0f} ms   {kb(js_bytes+css_bytes)}")
print(f"  categories API  {cat['total']:8.0f} ms   {kb(cat['bytes'])}")
print(f"  products API    {prod['total']:8.0f} ms   {kb(prod['bytes'])}")
print(f"  images (6-way)  {par_wall:8.0f} ms   {kb(total_img_bytes)}")
print(f"  {'-'*60}")
print(f"  naive sum       {html['total'] + sum(r['total'] for r in asset_results) + cat['total'] + prod['total'] + par_wall:8.0f} ms")
