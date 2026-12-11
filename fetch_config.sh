#!/usr/bin/env sh
set -eu

alice="ssh midi"
OUT="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)/alice_config.json"

echo "Подключаюсь к колонке ($alice)..."
$alice 'PY=$(command -v python3 || echo /opt/bin/python3); "$PY" -' <<'EOF' > "$OUT"
import json, os, platform, re

cfg = json.load(open("/system/vendor/quasar/quasar.cfg"))
dev_model = cfg.get("common", {}).get("deviceType", "cucumber")
g = json.load(open("/data/quasar/gsdkTokens.json"))
did = next((x["id"] for x in g if x.get("plt") == dev_model), g[0]["id"])

pid = next(
    p for p in os.listdir("/proc")
    if p.isdigit()
    and "maind" in open(f"/proc/{p}/cmdline", "rb").read().decode("utf-8", "ignore")
    and "--platformd" in open(f"/proc/{p}/cmdline", "rb").read().decode("utf-8", "ignore")
)

maps = open(f"/proc/{pid}/maps").read().splitlines()
mem = open(f"/proc/{pid}/mem", "rb")
found = []
for line in maps:
    parts = line.split()
    if len(parts) < 2 or "r" not in parts[1] or "w" not in parts[1]:
        continue
    start, end = [int(x, 16) for x in parts[0].split("-")]
    if end - start > 50 * 1024 * 1024:
        continue
    try:
        mem.seek(start)
        data = mem.read(end - start)
        found.extend(m.decode("ascii") for m in re.findall(b"y0_[A-Za-z0-9_-]{30,120}", data))
    except Exception:
        pass

out = {
    "auth_token": cfg["aliced"]["apiKey"],
    "oauth_token": max(set(found), key=len),
    "device_id": did,
    "device_model": dev_model,
    "device_manufacturer": "Yandex",
    "platform": "Linux",
    "os_version": platform.release(),
    "app_id": cfg["aliced"]["app_id"],
    "app_version": cfg["aliced"]["app_version"],
    "supported_features": cfg["aliced"]["supportedFeatures"],
    "experiments": cfg["aliced"]["experiments"],
}
print(json.dumps(out, ensure_ascii=False, indent=2))
EOF

echo "Готово! Конфиг сохранен в $OUT"
