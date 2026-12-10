"""Persistent, current-user browser rules that do not depend on the timer."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from breakguard_runtime import DATA_DIR


BLOCKED_DOMAINS = (
    "douyin.com", "iesdouyin.com", "douyinpic.com",
    "douyinvod.com", "douyinstatic.com", "douyincdn.com",
)
POLICY_KEYS = (
    r"Software\Policies\Microsoft\Edge\URLBlocklist",
    r"Software\Policies\Google\Chrome\URLBlocklist",
)


class PersistentBrowserPolicy:
    def __init__(self, registry=None, backup_dir: Path | None = None):
        if registry is None:
            import winreg
            registry = winreg
        self.registry = registry
        self.backup_dir = backup_dir or DATA_DIR / "policy-backups"

    def _values(self, path: str) -> dict:
        reg = self.registry
        try:
            with reg.OpenKey(reg.HKEY_CURRENT_USER, path, 0, reg.KEY_READ) as key:
                return {
                    name: {"value": value, "kind": kind}
                    for name, value, kind in (
                        reg.EnumValue(key, i) for i in range(reg.QueryInfoKey(key)[1])
                    )
                }
        except FileNotFoundError:
            return {}

    def is_active(self) -> bool:
        return all(
            set(BLOCKED_DOMAINS).issubset(
                item["value"] for item in self._values(path).values()
                if isinstance(item["value"], str)
            )
            for path in POLICY_KEYS
        )

    def install(self) -> None:
        snapshots = {path: self._values(path) for path in POLICY_KEYS}
        changes = []
        for path, values in snapshots.items():
            existing = {item["value"] for item in values.values() if isinstance(item["value"], str)}
            missing = [domain for domain in BLOCKED_DOMAINS if domain not in existing]
            if missing:
                free_slots = sum(str(index) not in values for index in range(1, 1001))
                if free_slots < len(missing):
                    raise RuntimeError("Browser blocklist is full; no existing rules were removed")
                changes.append((path, values, missing))
        if not changes:
            return

        self.backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        # Save only the edited lists, never unrelated browser/account settings.
        backup = self.backup_dir / f"url-blocklist-before-{stamp}.json"
        with backup.open("x", encoding="utf-8") as stream:
            json.dump(snapshots, stream, ensure_ascii=False, indent=2)

        reg = self.registry
        for path, values, missing in changes:
            index = 1
            with reg.CreateKeyEx(reg.HKEY_CURRENT_USER, path, 0, reg.KEY_READ | reg.KEY_WRITE) as key:
                for domain in missing:
                    while str(index) in values:
                        index += 1
                    if index > 1000:
                        raise RuntimeError("Browser blocklist is full; no existing rules were removed")
                    reg.SetValueEx(key, str(index), 0, reg.REG_SZ, domain)
                    values[str(index)] = {"value": domain, "kind": reg.REG_SZ}
                    index += 1


if __name__ == "__main__":
    policy = PersistentBrowserPolicy()
    policy.install()
    print(json.dumps({"configured": policy.is_active(), "domains": list(BLOCKED_DOMAINS)}))
